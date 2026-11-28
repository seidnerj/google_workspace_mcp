"""Draft lifecycle tools: list, get, update, send and delete an existing draft."""

import base64
from email import policy
from email.parser import BytesParser
from typing import Any, Callable, cast
from unittest.mock import AsyncMock, Mock

import httplib2
import pytest
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError

import auth.service_decorator as service_decorator
import gmail.gmail_tools as gmail_tools
from auth.scopes import GMAIL_COMPOSE_SCOPE, GMAIL_SEND_SCOPE
from core.utils import UserInputError
from gmail.gmail_tools import (
    _extract_search_metadata,
    _forward_gmail_message_impl,
    delete_gmail_draft,
    draft_gmail_message,
    get_gmail_draft,
    list_gmail_drafts,
    send_gmail_draft,
    update_gmail_draft,
)
from tests.gmail.test_forward_gmail_message import (
    create_mock_message,
    create_mock_service,
)

EMAIL = "user@example.com"
BAD_DRAFT_IDS = ["", "a/b", "r1?x=y", "..", "r1#", "r 1"]


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _tool(tool: Any) -> Callable[..., Any]:
    """The tool behind its real auth and HTTP error decorators."""
    return cast(Callable[..., Any], getattr(tool, "fn", tool))


def _http_error(status: int) -> HttpError:
    return HttpError(
        httplib2.Response({"status": status}),
        b'{"error": {"code": %d, "message": "Requested entity was not found."}}'
        % status,
    )


def _mock_gmail_service() -> Mock:
    """A Gmail double with the account's default Send-As entry."""
    service = Mock()
    service.users.return_value.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": EMAIL,
                "displayName": "Example User",
                "signature": "",
                "isPrimary": True,
                "isDefault": True,
                "verificationStatus": "accepted",
            }
        ]
    }
    # A standalone (non-reply) existing draft, read when an update omits thread_id.
    service.users.return_value.drafts.return_value.get.return_value.execute.return_value = {
        "id": "r-existing",
        "message": {"id": "m-old", "threadId": "t-old", "payload": {"headers": []}},
    }
    return service


def _drafts(service: Mock) -> Mock:
    return service.users.return_value.drafts.return_value


def _parse_raw(raw: str):
    return BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


@pytest.fixture
def decorated_service(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """A fake Gmail client injected behind the real auth and error decorators."""
    fake = Mock()
    monkeypatch.setattr(service_decorator, "_user_email_is_managed", lambda: False)
    monkeypatch.setattr(
        service_decorator,
        "_get_auth_context",
        AsyncMock(return_value=(None, None, None)),
    )
    monkeypatch.setattr(service_decorator, "_detect_oauth_version", lambda *args: False)
    monkeypatch.setattr(
        service_decorator,
        "_authenticate_service",
        AsyncMock(return_value=(fake, EMAIL)),
    )
    return fake


# --- update_gmail_draft -------------------------------------------------------


@pytest.mark.asyncio
async def test_update_replaces_existing_draft_instead_of_creating_one():
    service = _mock_gmail_service()
    _drafts(service).update.return_value.execute.return_value = {"id": "r-42"}

    result = await _unwrap(update_gmail_draft)(
        service=service,
        user_google_email=EMAIL,
        draft_id="r-42",
        to="recipient@example.com",
        subject="Revised",
        body="Second version",
        include_signature=False,
    )

    assert result.startswith("Draft updated! Draft ID: r-42")
    _drafts(service).create.assert_not_called()
    kwargs = _drafts(service).update.call_args.kwargs
    assert kwargs["userId"] == "me"
    assert kwargs["id"] == "r-42"
    assert kwargs["body"]["id"] == "r-42"
    assert "threadId" not in kwargs["body"]["message"]
    parsed = _parse_raw(kwargs["body"]["message"]["raw"])
    assert parsed["Subject"] == "Revised"
    assert "recipient@example.com" in parsed["To"]
    assert "Second version" in parsed.get_body(("plain",)).get_content()


@pytest.mark.asyncio
async def test_update_builds_the_same_message_as_draft_gmail_message():
    """Update shares draft_gmail_message's builder: same inputs, same MIME."""
    inputs = dict(
        user_google_email=EMAIL,
        to="recipient@example.com",
        cc="cc@example.com",
        bcc="bcc@example.com",
        subject="שלום",
        body="<p>שורה</p>",
        body_format="html",
        direction="rtl",
        include_signature=False,
        priority="high",
    )
    created = _mock_gmail_service()
    _drafts(created).create.return_value.execute.return_value = {"id": "r1"}
    await _unwrap(draft_gmail_message)(service=created, **inputs)

    updated = _mock_gmail_service()
    _drafts(updated).update.return_value.execute.return_value = {"id": "r1"}
    await _unwrap(update_gmail_draft)(service=updated, draft_id="r1", **inputs)

    created_msg = _parse_raw(
        _drafts(created).create.call_args.kwargs["body"]["message"]["raw"]
    )
    updated_msg = _parse_raw(
        _drafts(updated).update.call_args.kwargs["body"]["message"]["raw"]
    )
    for header in ("Subject", "To", "Cc", "Bcc", "From", "Importance"):
        assert created_msg[header] == updated_msg[header], header
    assert created_msg.get_content_type() == updated_msg.get_content_type()
    created_html = created_msg.get_body(("html",)).get_content()
    assert created_html == updated_msg.get_body(("html",)).get_content()
    assert 'dir="rtl"' in created_html


@pytest.mark.asyncio
async def test_update_keeps_reply_threaded_when_thread_id_is_passed():
    service = _mock_gmail_service()
    _drafts(service).update.return_value.execute.return_value = {"id": "r-7"}

    await _unwrap(update_gmail_draft)(
        service=service,
        user_google_email=EMAIL,
        draft_id="r-7",
        to="sender@example.com",
        subject="Re: Plan",
        body="Updated reply",
        thread_id="thread-1",
        in_reply_to="<orig@example.com>",
        references="<orig@example.com>",
        quote_original=False,
        include_signature=False,
    )

    message = _drafts(service).update.call_args.kwargs["body"]["message"]
    assert message["threadId"] == "thread-1"
    parsed = _parse_raw(message["raw"])
    assert parsed["In-Reply-To"] == "<orig@example.com>"
    # An explicit thread_id wins: the existing draft is never read.
    _drafts(service).get.assert_not_called()


def _existing_draft(service: Mock, *, thread_id: str, headers: list) -> None:
    _drafts(service).get.return_value.execute.return_value = {
        "id": "r-7",
        "message": {
            "id": "m-old",
            "threadId": thread_id,
            "payload": {"headers": headers},
        },
    }


@pytest.mark.asyncio
async def test_update_keeps_existing_reply_thread_when_thread_id_omitted():
    service = _mock_gmail_service()
    _existing_draft(
        service,
        thread_id="thread-9",
        headers=[
            {"name": "In-Reply-To", "value": "<parent@example.com>"},
            {"name": "References", "value": "<root@example.com> <parent@example.com>"},
        ],
    )
    _drafts(service).update.return_value.execute.return_value = {"id": "r-7"}

    result = await _unwrap(update_gmail_draft)(
        service=service,
        user_google_email=EMAIL,
        draft_id="r-7",
        to="sender@example.com",
        subject="Re: Plan",
        body="Updated reply",
        quote_original=False,
        include_signature=False,
    )

    _drafts(service).get.assert_called_once_with(
        userId="me", id="r-7", format="metadata"
    )
    message = _drafts(service).update.call_args.kwargs["body"]["message"]
    assert message["threadId"] == "thread-9"
    parsed = _parse_raw(message["raw"])
    assert parsed["In-Reply-To"] == "<parent@example.com>"
    assert " ".join(parsed["References"].split()) == (
        "<root@example.com> <parent@example.com>"
    )
    assert "Kept the draft in its existing thread thread-9" in result


@pytest.mark.asyncio
async def test_update_explicit_reply_headers_override_preserved_ones():
    service = _mock_gmail_service()
    _existing_draft(
        service,
        thread_id="thread-9",
        headers=[
            {"name": "In-Reply-To", "value": "<parent@example.com>"},
            {"name": "References", "value": "<parent@example.com>"},
        ],
    )
    _drafts(service).update.return_value.execute.return_value = {"id": "r-7"}

    await _unwrap(update_gmail_draft)(
        service=service,
        user_google_email=EMAIL,
        draft_id="r-7",
        to="sender@example.com",
        subject="Re: Plan",
        body="Updated reply",
        in_reply_to="<other@example.com>",
        references="<parent@example.com> <other@example.com>",
        quote_original=False,
        include_signature=False,
    )

    message = _drafts(service).update.call_args.kwargs["body"]["message"]
    assert message["threadId"] == "thread-9"
    parsed = _parse_raw(message["raw"])
    assert parsed["In-Reply-To"] == "<other@example.com>"


@pytest.mark.asyncio
async def test_update_leaves_standalone_draft_unthreaded():
    """Every message has a threadId; without In-Reply-To the draft is not a reply."""
    service = _mock_gmail_service()
    _existing_draft(
        service,
        thread_id="thread-own",
        headers=[{"name": "Subject", "value": "Hello"}],
    )
    _drafts(service).update.return_value.execute.return_value = {"id": "r-7"}

    result = await _unwrap(update_gmail_draft)(
        service=service,
        user_google_email=EMAIL,
        draft_id="r-7",
        to="recipient@example.com",
        subject="Hello again",
        body="New text",
        include_signature=False,
    )

    _drafts(service).get.assert_called_once()
    message = _drafts(service).update.call_args.kwargs["body"]["message"]
    assert "threadId" not in message
    assert "In-Reply-To" not in _parse_raw(message["raw"])
    assert "Kept the draft" not in result


@pytest.mark.asyncio
async def test_update_missing_draft_fails_before_saving(decorated_service):
    _drafts(decorated_service).get.return_value.execute.side_effect = _http_error(404)
    with pytest.raises(ToolError, match="update_gmail_draft"):
        await _tool(update_gmail_draft)(
            user_google_email=EMAIL,
            draft_id="r-missing",
            to="recipient@example.com",
            subject="S",
            body="B",
            include_signature=False,
        )
    _drafts(decorated_service).update.assert_not_called()


@pytest.mark.asyncio
async def test_update_with_attachment_reports_count(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(tmp_path))
    attachment = tmp_path / "notes.txt"
    attachment.write_text("attached text", encoding="utf-8")
    service = _mock_gmail_service()
    _drafts(service).update.return_value.execute.return_value = {"id": "r-9"}

    result = await _unwrap(update_gmail_draft)(
        service=service,
        user_google_email=EMAIL,
        draft_id="r-9",
        to="recipient@example.com",
        subject="With file",
        body="See attached.",
        attachments=[{"path": str(attachment)}],
        include_signature=False,
    )

    assert result.startswith("Draft updated with 1 attachment(s)! Draft ID: r-9")
    raw = base64.urlsafe_b64decode(
        _drafts(service).update.call_args.kwargs["body"]["message"]["raw"]
    )
    assert b"notes.txt" in raw


@pytest.mark.asyncio
async def test_update_refuses_attachment_outside_allowed_dirs_without_saving(
    tmp_path, monkeypatch
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    blocked = tmp_path / "blocked.txt"
    blocked.write_text("secret", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(allowed))
    service = _mock_gmail_service()

    with pytest.raises(UserInputError, match="No valid attachments were added"):
        await _unwrap(update_gmail_draft)(
            service=service,
            user_google_email=EMAIL,
            draft_id="r-9",
            to="recipient@example.com",
            subject="With file",
            body="See attached.",
            attachments=[{"path": str(blocked)}],
            include_signature=False,
        )
    _drafts(service).update.assert_not_called()


@pytest.mark.asyncio
async def test_update_rejects_missing_body_like_draft_gmail_message():
    service = _mock_gmail_service()
    with pytest.raises(UserInputError, match="'subject' and 'body' are required"):
        await _unwrap(update_gmail_draft)(
            service=service,
            user_google_email=EMAIL,
            draft_id="r-1",
            subject="No body",
        )
    _drafts(service).update.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_DRAFT_IDS)
async def test_update_rejects_unsafe_draft_id_before_any_request(bad):
    service = _mock_gmail_service()
    with pytest.raises(UserInputError, match="draft_id"):
        await _unwrap(update_gmail_draft)(
            service=service,
            user_google_email=EMAIL,
            draft_id=bad,
            to="recipient@example.com",
            subject="S",
            body="B",
        )
    assert service.mock_calls == []


@pytest.mark.asyncio
async def test_forward_as_draft_with_draft_id_updates_that_draft(monkeypatch):
    # A configured zone keeps the result free of the time zone fallback note.
    monkeypatch.setenv("GMAIL_DISPLAY_TIMEZONE", "UTC")
    message = create_mock_message(
        subject="Quarterly",
        from_addr="alice@example.com",
        to_addr="bob@example.com",
        text_body="See below.",
    )
    service = create_mock_service(message)
    service.users().drafts().update().execute.return_value = {"id": "r-fwd"}

    result = await _forward_gmail_message_impl(
        service=service,
        calendar_service=None,
        message_id="msg1",
        to="carol@example.com",
        user_google_email="me@example.com",
        as_draft=True,
        draft_id="r-fwd",
    )

    assert result == "Forward draft updated! Draft ID: r-fwd"
    drafts = service.users.return_value.drafts.return_value
    assert drafts.update.call_args.kwargs["id"] == "r-fwd"
    drafts.create.assert_not_called()
    service.users.return_value.messages.return_value.send.return_value.execute.assert_not_called()


# --- list_gmail_drafts --------------------------------------------------------


@pytest.mark.asyncio
async def test_list_drafts_formats_ids_headers_and_snippet(monkeypatch):
    service = Mock()
    _drafts(service).list.return_value.execute.return_value = {
        "drafts": [
            {"id": "r-1", "message": {"id": "m-1", "threadId": "t-1"}},
            {"id": "r-2", "message": {"id": "m-2", "threadId": "t-2"}},
        ],
        "nextPageToken": "next-token",
    }
    fetch = AsyncMock(
        return_value={
            "m-1": {
                "To": "alice@example.com",
                "Cc": "bob@example.com",
                "Subject": "Hello",
                "Date": "Fri, 27 Nov 2026 10:00:00 +0200",
                "Snippet": "Hi Alice",
            },
            "m-2": {"Subject": "", "Date": "Sat, 28 Nov 2026 09:00:00 +0200"},
        }
    )
    monkeypatch.setattr(gmail_tools, "_fetch_search_result_headers", fetch)

    result = await _unwrap(list_gmail_drafts)(
        service=service,
        user_google_email=EMAIL,
        query="to:alice",
        page_size=2,
        page_token="tok",
    )

    _drafts(service).list.assert_called_once_with(
        userId="me", maxResults=2, q="to:alice", pageToken="tok"
    )
    fetch.assert_awaited_once_with(service, ["m-1", "m-2"])
    assert "Found 2 drafts matching 'to:alice':" in result
    assert "1. Draft ID: r-1" in result
    assert "Message ID: m-1" in result
    assert "Thread ID: t-1" in result
    assert "To: alice@example.com" in result
    assert "Cc: bob@example.com" in result
    assert "Subject: Hello" in result
    assert "Snippet: Hi Alice" in result
    assert "To: (no recipients)" in result
    assert "Subject: (no subject)" in result
    assert "page_token='next-token'" in result


@pytest.mark.asyncio
async def test_list_drafts_empty():
    service = Mock()
    _drafts(service).list.return_value.execute.return_value = {}

    result = await _unwrap(list_gmail_drafts)(
        service=service, user_google_email=EMAIL, query="subject:none"
    )

    assert result == "No drafts found matching 'subject:none'."
    _drafts(service).list.assert_called_once_with(
        userId="me", maxResults=10, q="subject:none"
    )


@pytest.mark.asyncio
async def test_list_drafts_degrades_when_header_fetch_fails(monkeypatch):
    service = Mock()
    _drafts(service).list.return_value.execute.return_value = {
        "drafts": [{"id": "r-1", "message": {"id": "m-1", "threadId": "t-1"}}]
    }
    monkeypatch.setattr(
        gmail_tools,
        "_fetch_search_result_headers",
        AsyncMock(side_effect=RuntimeError("batch down")),
    )

    result = await _unwrap(list_gmail_drafts)(service=service, user_google_email=EMAIL)

    assert "Draft ID: r-1" in result
    assert "Headers: unavailable (metadata fetch failed)" in result


def test_search_metadata_carries_snippet():
    metadata = _extract_search_metadata(
        {
            "snippet": "Preview text",
            "labelIds": ["DRAFT"],
            "payload": {"headers": [{"name": "To", "value": "a@example.com"}]},
        }
    )
    assert metadata == {
        "To": "a@example.com",
        "Labels": "DRAFT",
        "Snippet": "Preview text",
    }


# --- get_gmail_draft ----------------------------------------------------------


@pytest.mark.asyncio
async def test_get_draft_shows_headers_bcc_body_and_attachments():
    service = Mock()
    _drafts(service).get.return_value.execute.return_value = {
        "id": "r-5",
        "message": {
            "id": "m-5",
            "threadId": "t-5",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "Subject", "value": "Draft subject"},
                    {"name": "From", "value": "Example User <user@example.com>"},
                    {"name": "To", "value": "alice@example.com"},
                    {"name": "Bcc", "value": "hidden@example.com"},
                ],
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": _b64("Body text")}},
                    {
                        "mimeType": "application/pdf",
                        "filename": "plan.pdf",
                        "body": {"attachmentId": "att-1", "size": 2048},
                    },
                ],
            },
        },
    }

    result = await _unwrap(get_gmail_draft)(
        service=service, user_google_email=EMAIL, draft_id="r-5"
    )

    _drafts(service).get.assert_called_once_with(userId="me", id="r-5", format="full")
    assert result.startswith("Draft ID: r-5\nMessage ID: m-5\n")
    assert "Subject: Draft subject" in result
    assert "To: alice@example.com" in result
    assert "Bcc: hidden@example.com" in result
    assert "Thread ID: t-5" in result
    assert "Body text" in result
    assert "plan.pdf (application/pdf, 2.0 KB)" in result
    assert "get_gmail_attachment_content(message_id='m-5'" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_DRAFT_IDS)
async def test_get_draft_rejects_unsafe_id(bad):
    service = Mock()
    with pytest.raises(UserInputError, match="draft_id"):
        await _unwrap(get_gmail_draft)(
            service=service, user_google_email=EMAIL, draft_id=bad
        )
    assert service.mock_calls == []


@pytest.mark.asyncio
async def test_get_draft_not_found_becomes_tool_error(decorated_service):
    _drafts(decorated_service).get.return_value.execute.side_effect = _http_error(404)
    with pytest.raises(ToolError, match="get_gmail_draft"):
        await _tool(get_gmail_draft)(user_google_email=EMAIL, draft_id="r-missing")


# --- send_gmail_draft ---------------------------------------------------------


@pytest.mark.asyncio
async def test_send_draft_sends_by_id_without_retries():
    service = Mock()
    _drafts(service).send.return_value.execute.return_value = {
        "id": "m-sent",
        "threadId": "t-sent",
        "labelIds": ["SENT"],
    }

    result = await _unwrap(send_gmail_draft)(
        service=service, user_google_email=EMAIL, draft_id="r-3"
    )

    assert result == "Draft sent! Message ID: m-sent, Thread ID: t-sent"
    _drafts(service).send.assert_called_once_with(userId="me", body={"id": "r-3"})
    _drafts(service).send.return_value.execute.assert_called_once_with(num_retries=0)
    service.users.return_value.messages.return_value.send.return_value.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_DRAFT_IDS)
async def test_send_draft_rejects_unsafe_id(bad):
    service = Mock()
    with pytest.raises(UserInputError, match="draft_id"):
        await _unwrap(send_gmail_draft)(
            service=service, user_google_email=EMAIL, draft_id=bad
        )
    assert service.mock_calls == []


@pytest.mark.asyncio
async def test_send_draft_not_found_becomes_tool_error(decorated_service):
    _drafts(decorated_service).send.return_value.execute.side_effect = _http_error(404)
    with pytest.raises(ToolError, match="send_gmail_draft"):
        await _tool(send_gmail_draft)(user_google_email=EMAIL, draft_id="r-gone")


def test_send_draft_requires_send_scope_as_well_as_compose():
    """The --permissions 'drafts' level (compose without send) must not expose it."""
    scopes = set(_tool(send_gmail_draft)._required_google_scopes)
    assert {GMAIL_COMPOSE_SCOPE, GMAIL_SEND_SCOPE} <= scopes


# --- delete_gmail_draft -------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_draft():
    service = Mock()
    _drafts(service).delete.return_value.execute.return_value = ""

    result = await _unwrap(delete_gmail_draft)(
        service=service, user_google_email=EMAIL, draft_id="r-8"
    )

    assert result == "Draft r-8 permanently deleted."
    _drafts(service).delete.assert_called_once_with(userId="me", id="r-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD_DRAFT_IDS)
async def test_delete_draft_rejects_unsafe_id(bad):
    service = Mock()
    with pytest.raises(UserInputError, match="draft_id"):
        await _unwrap(delete_gmail_draft)(
            service=service, user_google_email=EMAIL, draft_id=bad
        )
    assert service.mock_calls == []


@pytest.mark.asyncio
async def test_delete_draft_not_found_becomes_tool_error(decorated_service):
    _drafts(decorated_service).delete.return_value.execute.side_effect = _http_error(
        404
    )
    with pytest.raises(ToolError, match="delete_gmail_draft"):
        await _tool(delete_gmail_draft)(user_google_email=EMAIL, draft_id="r-gone")


@pytest.mark.asyncio
async def test_update_into_a_thread_whose_messages_are_all_hidden_names_the_cause():
    service = _mock_gmail_service()
    service.users.return_value.threads.return_value.get.return_value.execute.return_value = {
        "messages": [
            {
                "labelIds": ["TRASH"],
                "payload": {
                    "headers": [
                        {"name": "Message-ID", "value": "<gone@example.com>"},
                        {"name": "Subject", "value": "Plan"},
                        {"name": "From", "value": "sender@example.com"},
                    ]
                },
            }
        ]
    }

    with pytest.raises(UserInputError, match="is in Trash or Spam"):
        await _unwrap(update_gmail_draft)(
            service=service,
            user_google_email=EMAIL,
            draft_id="r-9",
            body="Updated reply",
            thread_id="thread-1",
            include_signature=False,
        )

    _drafts(service).update.assert_not_called()
