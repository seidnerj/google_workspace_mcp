"""Tests for the outbound guard: settings, tool filtering, mail and events."""

import base64
from collections.abc import Iterator
from dataclasses import replace
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import core.server  # noqa: F401  (registers start_google_auth)
import gmail.gmail_send_transport as transport
from core import outbound_guard as og
from core import tool_registry
from core.utils import UserInputError
from gcalendar.calendar_tools import manage_event
from gmail.gmail_tools import _resolve_url_attachments, send_gmail_message

ME = "agent@example.com"
FRIEND = "friend@example.com"
STRANGER = "stranger@example.net"
SHARED = "owner@example.com"


def _unwrap(tool: Any) -> Any:
    tool = getattr(tool, "fn", tool)
    while hasattr(tool, "__wrapped__"):
        tool = tool.__wrapped__
    return tool


def _guard(dry_run: bool = False) -> og.OutboundGuard:
    return og.OutboundGuard(
        recipients=frozenset({FRIEND}),
        calendars=frozenset({ME, SHARED}),
        gmail_dry_run=dry_run,
        calendar_dry_run=dry_run,
    )


@pytest.fixture(autouse=True)
def _guard_on() -> Iterator[None]:
    og.set_outbound_guard(_guard())
    yield
    og.set_outbound_guard(None)


# --- settings ---------------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in (
        og.RECIPIENTS_ENV,
        og.CALENDARS_ENV,
        og.OTHERS_ENV,
        og.GMAIL_DRY_RUN_ENV,
        og.CALENDAR_DRY_RUN_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_without_settings_nobody_is_allowed_and_dry_run_is_on(clean_env) -> None:
    assert og.load_outbound_guard() == og.OutboundGuard(
        frozenset(), frozenset(), True, True
    )


@pytest.mark.parametrize("value", ["false", "0", "no", "${GMAIL_DRY_RUN}", "of"])
def test_only_off_turns_dry_run_off(clean_env, value: str) -> None:
    clean_env.setenv(og.GMAIL_DRY_RUN_ENV, value)
    clean_env.setenv(og.CALENDAR_DRY_RUN_ENV, " OFF ")
    guard = og.load_outbound_guard()
    assert (guard.gmail_dry_run, guard.calendar_dry_run) == (True, False)


def test_addresses_are_read_in_one_spelling(clean_env) -> None:
    clean_env.setenv(og.RECIPIENTS_ENV, " Friend@Example.com, ,b@example.com")
    assert og.load_outbound_guard().recipients == {FRIEND, "b@example.com"}


@pytest.mark.parametrize("value", ["any", "*@example.com x", "@example.com", "${X}"])
def test_an_entry_that_is_not_an_address_stops_the_server(clean_env, value) -> None:
    clean_env.setenv(og.RECIPIENTS_ENV, value)
    with pytest.raises(ValueError, match="entry 1 is not an email address"):
        og.load_outbound_guard()


@pytest.mark.parametrize(
    "value,expected",
    [("", False), ("refuse", False), ("on", False), ("*", False), (" If-Named", True)],
)
def test_only_if_named_lets_a_call_name_others(clean_env, value, expected) -> None:
    clean_env.setenv(og.OTHERS_ENV, value)
    assert og.load_outbound_guard().others_if_named is expected


# --- tools ------------------------------------------------------------------


def _tool(read_only: Any) -> SimpleNamespace:
    return SimpleNamespace(annotations=SimpleNamespace(readOnlyHint=read_only))


def test_removes_every_other_tool_that_changes_something(monkeypatch) -> None:
    components = {
        "tool:search@": _tool(True),
        "tool:manage_gmail_filter@": _tool(False),
        "tool:unmarked@": _tool(None),
        "tool:bare@": SimpleNamespace(),
        "tool:send_gmail_message@": _tool(False),
        "tool:manage_event@": _tool(False),
        "tool:start_google_auth@": _tool(False),
    }
    removed: list[str] = []
    provider = SimpleNamespace(_components=components, remove_tool=removed.append)
    monkeypatch.setattr(tool_registry, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(tool_registry, "_enabled_tools", None)
    monkeypatch.setattr(tool_registry, "_disabled_tools", set())
    server = SimpleNamespace(local_provider=provider)

    tool_registry.filter_server_tools(server)
    assert sorted(removed) == ["bare", "manage_gmail_filter", "unmarked"]

    removed.clear()
    og.set_outbound_guard(None)
    tool_registry.filter_server_tools(server)
    assert removed == []


# --- mail -------------------------------------------------------------------


async def _transmit(
    headers: dict[str, str], bcc: Any = None, effective="api", confirmed: Any = None
) -> Any:
    message = EmailMessage()
    for name, value in headers.items():
        message[name] = value
    message.set_content("The exact text")
    service = MagicMock()
    send = service.users.return_value.messages.return_value.send
    send.return_value.execute.return_value = {"id": "sent-1"}
    try:
        result = await transport.dispatch_transmit(
            service,
            effective=effective,
            creds=MagicMock(),
            fallback_note="",
            raw_message_b64=base64.urlsafe_b64encode(message.as_bytes()).decode(),
            thread_id_final=None,
            sender=ME,
            to=None,
            cc=None,
            bcc=bcc,
            subject="",
            user_google_email=ME,
            action_label="Email sent",
            attachment_info="",
            trailing_note="",
            confirmed_recipients=confirmed,
        )
    finally:
        _transmit.sent = send.called  # type: ignore[attr-defined]
    return result


def _was_sent() -> bool:
    return _transmit.sent  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_mail_to_an_allowed_address_is_sent() -> None:
    assert "sent-1" in await _transmit({"To": f"A Friend <{FRIEND.upper()}>"})
    assert _was_sent()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"To": STRANGER},
        {"To": f"{FRIEND}, {STRANGER}"},
        {"To": FRIEND, "Cc": STRANGER},
        {"To": FRIEND, "Bcc": STRANGER},
        {"To": f'"{STRANGER}" <{FRIEND}>'},
    ],
)
async def test_mail_that_names_anyone_else_is_refused(headers: dict[str, str]) -> None:
    with pytest.raises(UserInputError, match=f"Not done: {STRANGER} not on"):
        await _transmit(headers)
    assert not _was_sent()


@pytest.mark.asyncio
@pytest.mark.parametrize("effective", ["api", "smtp"])
async def test_an_envelope_only_recipient_is_checked(monkeypatch, effective) -> None:
    smtp = AsyncMock()
    monkeypatch.setattr(transport, "_dispatch_smtp", smtp)
    with pytest.raises(UserInputError, match=STRANGER):
        await _transmit({"To": FRIEND}, bcc=[STRANGER], effective=effective)
    assert not _was_sent()
    smtp.assert_not_called()


@pytest.mark.asyncio
async def test_mail_without_a_recipient_is_refused() -> None:
    with pytest.raises(UserInputError, match="names no recipient"):
        await _transmit({"Subject": "hi"})


@pytest.mark.asyncio
async def test_dry_run_shows_the_whole_mail_and_sends_nothing() -> None:
    og.set_outbound_guard(_guard(dry_run=True))
    with pytest.raises(UserInputError) as error:
        await _transmit({"From": ME, "To": FRIEND, "Bcc": FRIEND, "Subject": "שלום"})
    text = str(error.value)
    assert text.startswith("Not done: dry run is on.")
    for part in (f"From: {ME}", f"To: {FRIEND}", f"Bcc: {FRIEND}", "שלום", "The exact"):
        assert part in text
    assert not _was_sent()


@pytest.mark.asyncio
async def test_without_the_guard_mail_is_sent_as_before() -> None:
    og.set_outbound_guard(None)
    assert "sent-1" in await _transmit({"To": STRANGER})


@pytest.mark.asyncio
async def test_added_attachments_are_refused_before_anything_is_fetched(
    monkeypatch,
) -> None:
    fetch = AsyncMock()
    monkeypatch.setattr("gmail.gmail_tools._download_attachment_bytes", fetch)
    with pytest.raises(UserInputError, match="does not add attachments"):
        await _resolve_url_attachments([{"url": "https://example.net/?secret"}])
    fetch.assert_not_called()
    assert await _resolve_url_attachments(None) is None


@pytest.mark.asyncio
async def test_reply_all_recipients_are_checked_after_they_are_derived() -> None:
    """The recipients come from the thread, not from an argument."""

    def header(name: str, value: str) -> dict[str, str]:
        return {"name": name, "value": value}

    service = MagicMock()
    users = service.users.return_value
    users.threads.return_value.get.return_value.execute.return_value = {
        "messages": [
            {
                "id": "m1",
                "labelIds": ["INBOX"],
                "payload": {
                    "mimeType": "text/plain",
                    "body": {"data": ""},
                    "headers": [
                        header("From", FRIEND),
                        header("To", f"{ME}, {STRANGER}"),
                        header("Subject", "Visit"),
                        header("Message-ID", "<m1@example.com>"),
                    ],
                },
            }
        ]
    }
    send_as = users.settings.return_value.sendAs.return_value
    send_as.list.return_value.execute.return_value = {"sendAs": []}

    with pytest.raises(UserInputError, match=f"Not done: {STRANGER} not on"):
        await _unwrap(send_gmail_message)(
            service,
            ME,
            body="ok",
            thread_id="t1",
            reply_all=True,
            include_signature=False,
        )
    users.messages.return_value.send.assert_not_called()


# --- events -----------------------------------------------------------------


def _calendar(event: dict[str, Any], pages: Any = (), account: str = ME) -> MagicMock:
    service = MagicMock()
    primary = service.calendars.return_value.get.return_value
    primary.execute.return_value = {"id": account}
    events = service.events.return_value
    events.get.return_value.execute.return_value = event
    requests = []
    for page in pages:
        request = MagicMock()
        request.execute.return_value = {"items": page}
        requests.append(request)
    events.instances.return_value = requests[0] if requests else None
    events.instances_next.side_effect = [*requests[1:], None]
    done = {"id": "e1", "summary": "Visit"}
    for method in ("insert", "patch", "delete", "move"):
        getattr(events, method).return_value.execute.return_value = done
    return service


def _changed(service: MagicMock) -> bool:
    events = service.events.return_value
    return any(
        getattr(events, method).called
        for method in ("insert", "patch", "update", "delete", "move")
    )


async def _manage(
    service: MagicMock, action: str, user_google_email: str = ME, **kwargs: Any
) -> str:
    return await _unwrap(manage_event)(
        service, user_google_email, action=action, **kwargs
    )


NEW = {
    "summary": "Visit",
    "start_time": "2030-01-01T10:00:00Z",
    "end_time": "2030-01-01T11:00:00Z",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar_id", ["primary", ME, SHARED])
async def test_creates_on_an_allowed_calendar(calendar_id: str) -> None:
    service = _calendar({})
    await _manage(service, "create", calendar_id=calendar_id, attendees=[FRIEND], **NEW)
    assert _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs,refused",
    [
        ({"calendar_id": STRANGER}, STRANGER),
        ({"attendees": [FRIEND, STRANGER]}, STRANGER),
        ({"attendees": [{"email": STRANGER}], "send_updates": "none"}, STRANGER),
    ],
)
async def test_create_refuses_other_calendars_and_guests(kwargs, refused) -> None:
    service = _calendar({})
    with pytest.raises(UserInputError, match=f"Not done: {refused} not on"):
        await _manage(service, "create", **NEW, **kwargs)
    assert not _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,event,kwargs",
    [
        ("create", {}, {**NEW, "attendees": [STRANGER]}),
        ("delete", {"attendees": [{"email": STRANGER}]}, {"event_id": "e1"}),
        ("delete", {"organizer": {"email": STRANGER}}, {"event_id": "e1"}),
    ],
)
async def test_naming_a_guest_as_the_user_does_not_exempt_them(
    action, event, kwargs
) -> None:
    service = _calendar(event)
    with pytest.raises(UserInputError, match=f"Not done: {STRANGER} not on"):
        await _manage(service, action, STRANGER, calendar_id=SHARED, **kwargs)
    assert not _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize("user_google_email", [ME, SHARED])
async def test_primary_is_the_calendar_of_the_login_in_use(user_google_email) -> None:
    """Naming an allowed address must not make another login's calendar look allowed."""
    service = _calendar({}, account=STRANGER)
    with pytest.raises(UserInputError, match="does not belong to user_google_email"):
        await _manage(service, "create", user_google_email, **NEW)
    with pytest.raises(UserInputError, match="does not belong to user_google_email"):
        await _manage(
            service,
            "move",
            user_google_email,
            calendar_id=SHARED,
            event_id="e1",
            destination_calendar_id="primary",
        )
    with pytest.raises(UserInputError, match=f"Not done: {STRANGER} not on"):
        await _manage(service, "create", STRANGER, **NEW)
    assert not _changed(service)


GUEST = {"attendees": [{"email": FRIEND}, {"email": STRANGER}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,kwargs",
    [
        ("update", {"summary": "New"}),
        ("update", {"attendees": [FRIEND]}),
        ("delete", {}),
        ("move", {"destination_calendar_id": SHARED}),
    ],
)
@pytest.mark.parametrize(
    "event",
    [
        GUEST,
        {"organizer": {"email": STRANGER}},
        {"attendeesOmitted": True},
        {"attendees": [{"displayName": "No address"}]},
    ],
)
async def test_an_event_with_anyone_else_on_it_is_left_alone(
    action, kwargs, event
) -> None:
    service = _calendar(event)
    with pytest.raises(UserInputError, match="Not done"):
        await _manage(service, action, event_id="e1", **kwargs)
    assert not _changed(service)


@pytest.mark.asyncio
async def test_move_to_another_calendar_is_refused() -> None:
    service = _calendar({})
    with pytest.raises(UserInputError, match=STRANGER):
        await _manage(service, "move", event_id="e1", destination_calendar_id=STRANGER)
    assert not _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,kwargs", [("update", {"summary": "x"}), ("delete", {})]
)
async def test_a_series_is_checked_date_by_date(action, kwargs) -> None:
    series = {"recurrence": ["RRULE:FREQ=DAILY"], "organizer": {"email": ME}}
    service = _calendar(series, pages=[[{}], [GUEST]])
    with pytest.raises(UserInputError, match=STRANGER):
        await _manage(service, action, event_id="e1", **kwargs)
    assert not _changed(service)

    service = _calendar(series, pages=[[{}], [{"attendees": [{"email": FRIEND}]}]])
    await _manage(service, action, event_id="e1", **kwargs)
    assert _changed(service)


@pytest.mark.asyncio
async def test_this_and_following_checks_the_whole_series() -> None:
    service = _calendar({"recurringEventId": "s1"}, pages=[[GUEST]])
    with pytest.raises(UserInputError, match=STRANGER):
        await _manage(
            service, "update", event_id="s1_1", summary="x", this_and_following=True
        )
    service.events.return_value.instances.assert_called_once_with(
        calendarId="primary", eventId="s1"
    )
    assert not _changed(service)


@pytest.mark.asyncio
async def test_an_answer_reaches_only_the_organizer() -> None:
    guests = [{"email": ME, "self": True}, {"email": STRANGER}]
    service = _calendar({"organizer": {"email": FRIEND}, "attendees": guests})
    await _manage(service, "rsvp", event_id="e1", response="accepted")
    assert _changed(service)

    service = _calendar({"organizer": {"email": STRANGER}, "attendees": guests})
    with pytest.raises(UserInputError, match=STRANGER):
        await _manage(service, "rsvp", event_id="e1", response="accepted")
    assert not _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,kwargs",
    [("create", NEW), ("delete", {"event_id": "e1"})],
)
async def test_dry_run_shows_the_event_change_and_does_nothing(action, kwargs) -> None:
    og.set_outbound_guard(_guard(dry_run=True))
    service = _calendar({"summary": "Visit"})
    with pytest.raises(UserInputError) as error:
        await _manage(service, action, calendar_id=SHARED, **kwargs)
    text = str(error.value)
    assert "Not done: dry run is on." in text
    assert f"action: {action}" in text and f"calendar_id: {SHARED}" in text
    assert "Visit" in text
    assert not _changed(service)


@pytest.mark.asyncio
async def test_without_the_guard_events_change_as_before() -> None:
    og.set_outbound_guard(None)
    service = _calendar(GUEST)
    await _manage(service, "delete", event_id="e1")
    service.events.return_value.instances.assert_not_called()
    assert _changed(service)


# --- naming others ----------------------------------------------------------

OTHER = "other@example.net"


@pytest.fixture
def if_named() -> None:
    og.set_outbound_guard(replace(_guard(), others_if_named=True))


@pytest.mark.asyncio
async def test_naming_others_changes_nothing_unless_the_operator_allows_it() -> None:
    with pytest.raises(UserInputError, match=f"Not done: {STRANGER} not on"):
        await _transmit({"To": STRANGER}, confirmed=[STRANGER])
    service = _calendar({})
    with pytest.raises(UserInputError, match=f"Not done: {STRANGER} not on"):
        await _manage(
            service,
            "create",
            attendees=[STRANGER],
            confirmed_recipients=[STRANGER],
            **NEW,
        )
    assert not _was_sent() and not _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [None, [], [STRANGER], [FRIEND, STRANGER]])
async def test_mail_to_others_must_name_every_one_of_them(if_named, confirmed) -> None:
    headers = {"To": f"{FRIEND}, {STRANGER}", "Bcc": OTHER}
    with pytest.raises(UserInputError) as error:
        await _transmit(headers, confirmed=confirmed)
    assert f"would also reach {OTHER}, {STRANGER}." in str(error.value)
    assert not _was_sent()


@pytest.mark.asyncio
async def test_mail_goes_to_others_once_they_are_named(if_named) -> None:
    headers = {"To": f"{FRIEND}, {STRANGER}", "Bcc": OTHER}
    await _transmit(headers, confirmed=[OTHER, f" {STRANGER.upper()}"])
    assert _was_sent()
    await _transmit({"To": FRIEND})
    assert _was_sent()


@pytest.mark.asyncio
@pytest.mark.parametrize("forward", [False, True])
async def test_the_mail_tool_passes_the_named_people_on(
    monkeypatch, if_named, forward
) -> None:
    service = MagicMock()
    users = service.users.return_value
    send_as = users.settings.return_value.sendAs.return_value
    send_as.list.return_value.execute.return_value = {"sendAs": []}
    users.messages.return_value.get.return_value.execute.return_value = {
        "id": "m1",
        "payload": {
            "mimeType": "text/plain",
            "body": {"data": ""},
            "headers": [{"name": "From", "value": FRIEND}],
        },
    }
    send = AsyncMock(return_value={"id": "sent-1"})
    monkeypatch.setattr(transport, "send_message_once", send)
    kwargs = {"forward_message_id": "m1"} if forward else {}

    async def call(**more: Any) -> Any:
        return await _unwrap(send_gmail_message)(
            service,
            ME,
            to=STRANGER,
            subject="Visit",
            body="ok",
            include_signature=False,
            **kwargs,
            **more,
        )

    with pytest.raises(UserInputError, match=f"would also reach {STRANGER}"):
        await call()
    send.assert_not_called()
    await call(confirmed_recipients=[STRANGER])
    send.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,event,kwargs",
    [
        ("create", {}, {**NEW, "attendees": [STRANGER]}),
        ("update", GUEST, {"event_id": "e1", "summary": "New"}),
        ("delete", GUEST, {"event_id": "e1"}),
        (
            "rsvp",
            {
                "organizer": {"email": STRANGER},
                "attendees": [{"email": ME, "self": True}],
            },
            {"event_id": "e1", "response": "accepted"},
        ),
    ],
)
async def test_an_event_with_others_changes_only_when_they_are_named(
    if_named, action, event, kwargs
) -> None:
    service = _calendar(event)
    with pytest.raises(UserInputError, match=f"would also reach {STRANGER}"):
        await _manage(service, action, **kwargs)
    assert not _changed(service)
    await _manage(service, action, confirmed_recipients=[STRANGER], **kwargs)
    assert _changed(service)


@pytest.mark.asyncio
async def test_guests_that_cannot_be_seen_cannot_be_confirmed(if_named) -> None:
    service = _calendar({"attendeesOmitted": True})
    with pytest.raises(UserInputError, match="does not show all its guests"):
        await _manage(service, "delete", event_id="e1", confirmed_recipients=[STRANGER])
    assert not _changed(service)


EVERY_ACTION = [
    ("create", {}, {**NEW, "attendees": [STRANGER]}),
    ("update", GUEST, {"event_id": "e1", "summary": "New"}),
    ("delete", GUEST, {"event_id": "e1"}),
    (
        "rsvp",
        {"organizer": {"email": STRANGER}, "attendees": [{"email": ME, "self": True}]},
        {"event_id": "e1", "response": "accepted"},
    ),
    ("move", GUEST, {"event_id": "e1", "destination_calendar_id": SHARED}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", ["calendar_id", "destination_calendar_id"])
@pytest.mark.parametrize("action,event,kwargs", EVERY_ACTION)
async def test_naming_someone_as_a_calendar_does_not_exempt_them(
    if_named, action, event, kwargs, argument
) -> None:
    service = _calendar(event)
    with pytest.raises(UserInputError, match=f"would also reach {STRANGER}"):
        await _manage(service, action, **{**kwargs, argument: STRANGER})
    assert not _changed(service)


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar_id", [STRANGER, "PRIMARY", "Group1@cal.example.net"])
@pytest.mark.parametrize(
    "action,kwargs",
    [
        ("create", NEW),
        ("update", {"event_id": "e1", "summary": "New"}),
        ("delete", {"event_id": "e1"}),
        ("rsvp", {"event_id": "e1", "response": "accepted"}),
        ("move", {"event_id": "e1", "destination_calendar_id": SHARED}),
    ],
)
async def test_a_calendar_that_is_not_on_the_list_must_be_named(
    if_named, action, kwargs, calendar_id
) -> None:
    """Anyone can share a calendar with the login and read what is written there."""
    guest = {"attendees": [{"email": ME, "self": True}]}
    service = _calendar(guest)
    with pytest.raises(UserInputError, match="would also reach"):
        await _manage(service, action, calendar_id=calendar_id, **kwargs)
    assert not _changed(service)
    await _manage(
        service,
        action,
        calendar_id=calendar_id,
        confirmed_recipients=[calendar_id],
        **kwargs,
    )
    assert _changed(service)


@pytest.mark.asyncio
async def test_a_move_to_a_calendar_that_is_not_on_the_list_must_name_it(
    if_named,
) -> None:
    service = _calendar({})
    move = {"event_id": "e1", "destination_calendar_id": STRANGER}
    with pytest.raises(UserInputError, match=f"would also reach {STRANGER}"):
        await _manage(service, "move", **move)
    assert not _changed(service)
    await _manage(service, "move", confirmed_recipients=[STRANGER], **move)
    assert _changed(service)


@pytest.mark.asyncio
async def test_dry_run_still_stops_a_call_that_names_others() -> None:
    og.set_outbound_guard(replace(_guard(dry_run=True), others_if_named=True))
    with pytest.raises(UserInputError, match="dry run is on"):
        await _transmit({"To": STRANGER}, confirmed=[STRANGER])
    assert not _was_sent()
