"""Only the SMTP transport writes a Date header, in the owner's time zone.

The Gmail API overwrites a client Date with the submission time in an offset
it chooses (live, 28 Nov 2026: a +0200 header came back +0100 on a draft and
-0800 on a send), so the API paths write none.
"""

import base64
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from unittest.mock import AsyncMock, Mock

import pytest

import gmail.gmail_send_transport as transport_mod
import gmail.gmail_tools as gmail_tools
from gmail.gmail_helpers import _prepare_gmail_message_web
from gmail.gmail_tools import (
    _forward_gmail_message_impl,
    draft_gmail_message,
    send_gmail_message,
    update_gmail_draft,
)
from tests.gmail.test_draft_gmail_message import (
    _calendar_service,
    _mock_gmail_service,
    _parse_raw_message,
    _unwrap,
)
from tests.gmail.test_forward_gmail_message import (
    create_mock_message,
    create_mock_service,
)

JERUSALEM = ZoneInfo("Asia/Jerusalem")
WINTER = datetime(2026, 11, 28, 16, 7, 38, tzinfo=timezone.utc)  # IST, +0200
SUMMER = datetime(2026, 7, 1, 6, 0, 0, tzinfo=timezone.utc)  # IDT, +0300


def _freeze(monkeypatch, instant):
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(gmail_tools, "datetime", _Frozen)


def _raw_headers(raw_b64: str) -> list[str]:
    raw = base64.urlsafe_b64decode(raw_b64).decode("utf-8")
    return raw.split("\r\n\r\n", 1)[0].split("\r\n")


def _builder_headers(sent_at):
    return _raw_headers(
        _prepare_gmail_message_web(
            subject="Project sync",
            plain_body="Hi",
            html_body="<div>Hi</div>",
            to="ada@example.com",
            from_email="grace@example.org",
            sent_at=sent_at,
        )
    )


def _sent_raw(service):
    return service.users.return_value.messages.return_value.send.call_args.kwargs[
        "body"
    ]["raw"]


def _drafts(service):
    return service.users.return_value.drafts.return_value


def _use_transport(monkeypatch, effective):
    """Route sends through ``effective``; capture SMTP-submitted bytes."""
    creds = Mock(scopes=set(), token="tok", valid=True)
    submitted = []

    async def fake_smtp(sender, recipients, raw_bytes, user_email, token):
        submitted.append(raw_bytes)
        return {}

    def resolve(_user):
        return (effective, creds if effective == "smtp" else None, "")

    monkeypatch.setattr(transport_mod, "send_via_smtp", fake_smtp)
    monkeypatch.setattr(transport_mod, "resolve_effective_transport", resolve)
    monkeypatch.setattr(gmail_tools, "resolve_effective_transport", resolve)
    monkeypatch.setattr(transport_mod, "_lookup_message_id", AsyncMock(return_value=""))
    return submitted


def _set_zone(monkeypatch, env):
    if env is None:
        monkeypatch.delenv("GMAIL_TIMEZONE", raising=False)
    else:
        monkeypatch.setenv("GMAIL_TIMEZONE", env)


async def _send(monkeypatch, *, transport, env, calendar_service=None, **extra):
    """Send once; return (result, parsed message as submitted)."""
    _set_zone(monkeypatch, env)
    submitted = _use_transport(monkeypatch, transport)
    service = _mock_gmail_service()
    service.users().messages().send().execute.return_value = {"id": "sent1"}
    kwargs = dict(
        service=service,
        calendar_service=calendar_service,
        user_google_email="user@example.com",
        to="ada@example.com",
        include_signature=False,
    )
    kwargs.update(extra or {"subject": "Hello", "body": "Hi"})
    result = await _unwrap(send_gmail_message)(**kwargs)
    if transport == "smtp":
        raw = BytesParser(policy=policy.default).parsebytes(submitted[0])
        return result, raw
    return result, _parse_raw_message(_sent_raw(service))


async def _draft(monkeypatch, tool, calendar_service=None, **extra):
    _set_zone(monkeypatch, None)
    service = _mock_gmail_service()
    _drafts(service).create.return_value.execute.return_value = {"id": "r1"}
    _drafts(service).update.return_value.execute.return_value = {"id": "r1"}
    # The standalone draft update_gmail_draft reads before replacing it.
    _drafts(service).get.return_value.execute.return_value = {
        "id": "r1",
        "message": {"id": "m-old", "threadId": "t-old", "payload": {"headers": []}},
    }
    await _unwrap(tool)(
        service=service,
        calendar_service=calendar_service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Hello",
        body="Hi",
        include_signature=False,
        **extra,
    )
    call = (
        _drafts(service).create
        if tool is draft_gmail_message
        else _drafts(service).update
    )
    return _parse_raw_message(call.call_args.kwargs["body"]["message"]["raw"])


# --- builder ------------------------------------------------------------------


def test_builder_writes_date_in_its_own_offset_after_mime_version():
    headers = _builder_headers(WINTER.astimezone(JERUSALEM))

    assert headers[0] == "MIME-Version: 1.0"
    assert headers[1] == "Date: Sat, 28 Nov 2026 18:07:38 +0200"


def test_builder_follows_daylight_saving_time():
    headers = _builder_headers(SUMMER.astimezone(JERUSALEM))

    assert "Date: Wed, 01 Jul 2026 09:00:00 +0300" in headers


def test_builder_omits_date_without_an_instant():
    headers = _builder_headers(None)

    assert not [h for h in headers if h.startswith("Date:")]


# --- send_gmail_message ---------------------------------------------------------


@pytest.mark.asyncio
async def test_api_send_writes_no_date_and_skips_the_zone_lookup(monkeypatch):
    calendar = _calendar_service("Asia/Jerusalem")

    result, parsed = await _send(
        monkeypatch, transport="api", env=None, calendar_service=calendar
    )

    assert parsed["Date"] is None
    calendar.settings.assert_not_called()
    assert "time zone" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("instant", "offset"), [(WINTER, "+0200"), (SUMMER, "+0300")], ids=["IST", "IDT"]
)
async def test_smtp_send_dates_the_message_now_in_the_configured_zone(
    monkeypatch, instant, offset
):
    _freeze(monkeypatch, instant)

    result, parsed = await _send(monkeypatch, transport="smtp", env="Asia/Jerusalem")

    assert parsed["Date"].endswith(offset)
    assert parsedate_to_datetime(parsed["Date"]) == instant
    assert "via SMTP!" in result
    assert "time zone" not in result


@pytest.mark.asyncio
async def test_smtp_send_uses_the_calendar_time_zone_when_none_is_configured(
    monkeypatch,
):
    _freeze(monkeypatch, WINTER)
    calendar = _calendar_service("America/New_York")

    _, parsed = await _send(
        monkeypatch, transport="smtp", env=None, calendar_service=calendar
    )

    assert parsed["Date"] == "Sat, 28 Nov 2026 11:07:38 -0500"


@pytest.mark.asyncio
async def test_smtp_send_without_a_zone_leaves_date_to_gmail_and_says_so(
    monkeypatch,
):
    result, parsed = await _send(
        monkeypatch, transport="smtp", env=None, calendar_service=None
    )

    assert parsed["Date"] is None
    assert "SMTP transport" in result
    assert "GMAIL_TIMEZONE" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "dated"), [("api", False), ("smtp", True)])
async def test_forward_send_is_dated_only_over_smtp(monkeypatch, transport, dated):
    _freeze(monkeypatch, WINTER)
    _set_zone(monkeypatch, "Asia/Jerusalem")
    submitted = _use_transport(monkeypatch, transport)
    service = create_mock_service(create_mock_message(text_body="Body"))

    await _forward_gmail_message_impl(
        service=service,
        calendar_service=None,
        message_id="msg123",
        to="recipient@example.com",
        user_google_email="me@example.com",
    )

    if transport == "smtp":
        parsed = BytesParser(policy=policy.default).parsebytes(submitted[0])
    else:
        raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
        parsed = _parse_raw_message(raw)
    expected = "Sat, 28 Nov 2026 18:07:38 +0200" if dated else None
    assert parsed["Date"] == expected


# --- drafts: API-only, so never dated -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [draft_gmail_message, update_gmail_draft])
async def test_drafts_carry_no_date_and_skip_the_zone_lookup(monkeypatch, tool):
    calendar = _calendar_service("Asia/Jerusalem")
    extra = {"draft_id": "r1"} if tool is update_gmail_draft else {}

    parsed = await _draft(monkeypatch, tool, calendar_service=calendar, **extra)

    assert parsed["Date"] is None
    calendar.settings.assert_not_called()


# --- diagnostics -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "calendar_zone", "expected"),
    [
        ("Asia/Jerusalem", None, "Gmail time zone Asia/Jerusalem, from GMAIL_TIMEZONE"),
        (
            None,
            "Europe/Paris",
            "Gmail time zone Europe/Paris, from the Calendar time zone setting",
        ),
    ],
    ids=["env", "calendar"],
)
async def test_resolved_zone_and_its_source_are_logged(
    monkeypatch, caplog, env, calendar_zone, expected
):
    """The log says which zone was used, to diagnose a wrong one."""
    calendar = _calendar_service(calendar_zone) if calendar_zone else None
    with caplog.at_level("INFO", logger="gmail.gmail_tools"):
        await _send(monkeypatch, transport="smtp", env=env, calendar_service=calendar)

    assert expected in caplog.text
