"""Outgoing messages carry a Date header in the account owner's time zone.

Without one, Gmail stamps the submission time with an offset of its own
choosing (seen +0000, +0100 and -0800 for an Asia/Jerusalem account).
"""

import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import pytest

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


async def _send(monkeypatch, *, env, calendar_service=None):
    if env is None:
        monkeypatch.delenv("GMAIL_TIMEZONE", raising=False)
    else:
        monkeypatch.setenv("GMAIL_TIMEZONE", env)
    service = _mock_gmail_service()
    service.users().messages().send().execute.return_value = {"id": "sent1"}
    result = await _unwrap(send_gmail_message)(
        service=service,
        calendar_service=calendar_service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Hello",
        body="Hi",
        include_signature=False,
    )
    return result, _parse_raw_message(_sent_raw(service))


async def _draft(monkeypatch, tool, **extra):
    monkeypatch.setenv("GMAIL_TIMEZONE", "Asia/Jerusalem")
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
@pytest.mark.parametrize(
    ("instant", "offset"), [(WINTER, "+0200"), (SUMMER, "+0300")], ids=["IST", "IDT"]
)
async def test_send_dates_the_message_now_in_the_configured_zone(
    monkeypatch, instant, offset
):
    _freeze(monkeypatch, instant)

    result, parsed = await _send(monkeypatch, env="Asia/Jerusalem")

    assert parsed["Date"].endswith(offset)
    assert parsedate_to_datetime(parsed["Date"]) == instant
    assert "time zone" not in result


@pytest.mark.asyncio
async def test_send_uses_the_calendar_time_zone_when_none_is_configured(monkeypatch):
    _freeze(monkeypatch, WINTER)
    calendar = _calendar_service("America/New_York")

    _, parsed = await _send(monkeypatch, env=None, calendar_service=calendar)

    assert parsed["Date"] == "Sat, 28 Nov 2026 11:07:38 -0500"


@pytest.mark.asyncio
async def test_send_without_a_zone_leaves_date_to_gmail_and_says_so(monkeypatch):
    result, parsed = await _send(monkeypatch, env=None, calendar_service=None)

    assert parsed["Date"] is None
    assert "Date header" in result
    assert "GMAIL_TIMEZONE" in result


@pytest.mark.asyncio
async def test_forward_send_is_dated_in_the_owner_zone(monkeypatch):
    _freeze(monkeypatch, WINTER)
    monkeypatch.setenv("GMAIL_TIMEZONE", "Asia/Jerusalem")
    service = create_mock_service(create_mock_message(text_body="Body"))

    await _forward_gmail_message_impl(
        service=service,
        calendar_service=None,
        message_id="msg123",
        to="recipient@example.com",
        user_google_email="me@example.com",
    )

    raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
    assert _parse_raw_message(raw)["Date"] == "Sat, 28 Nov 2026 18:07:38 +0200"


# --- drafts: behind DRAFTS_CARRY_DATE_HEADER -------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [draft_gmail_message, update_gmail_draft])
async def test_drafts_carry_date_by_default(monkeypatch, tool):
    _freeze(monkeypatch, WINTER)
    extra = {"draft_id": "r1"} if tool is update_gmail_draft else {}

    parsed = await _draft(monkeypatch, tool, **extra)

    assert gmail_tools.DRAFTS_CARRY_DATE_HEADER is True
    assert parsed["Date"] == "Sat, 28 Nov 2026 18:07:38 +0200"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [draft_gmail_message, update_gmail_draft])
async def test_drafts_omit_date_when_switched_off(monkeypatch, tool):
    monkeypatch.setattr(gmail_tools, "DRAFTS_CARRY_DATE_HEADER", False)
    extra = {"draft_id": "r1"} if tool is update_gmail_draft else {}

    parsed = await _draft(monkeypatch, tool, **extra)

    assert parsed["Date"] is None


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
    """The log says which zone set the Date offset, to diagnose a wrong one."""
    calendar = _calendar_service(calendar_zone) if calendar_zone else None
    with caplog.at_level("INFO", logger="gmail.gmail_tools"):
        await _send(monkeypatch, env=env, calendar_service=calendar)

    assert expected in caplog.text
