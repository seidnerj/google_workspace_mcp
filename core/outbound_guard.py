"""
Outbound guard: limits whom the server may reach, for servers driven by an agent.

With ``--guard-outbound``, the only tools that change anything are the guarded ones.
They act only on allowed addresses and calendars, and only show what they would do
until the operator turns their dry run off. No tool argument changes these settings.
Anything missing or unclear keeps the guard closed.
"""

import base64
import logging
import os
import re
from dataclasses import dataclass
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses
from typing import Any, FrozenSet, Iterable, Mapping, Optional

from core.utils import UserInputError

logger = logging.getLogger(__name__)

RECIPIENTS_ENV = "WORKSPACE_MCP_ALLOWED_RECIPIENTS"
OTHERS_ENV = "WORKSPACE_MCP_OTHER_RECIPIENTS"
CALENDARS_ENV = "WORKSPACE_MCP_ALLOWED_CALENDARS"
ANY_CALENDAR = "*"
GMAIL_DRY_RUN_ENV = "WORKSPACE_MCP_GMAIL_DRY_RUN"
CALENDAR_DRY_RUN_ENV = "WORKSPACE_MCP_CALENDAR_DRY_RUN"

GUARDED_TOOLS = frozenset({"send_gmail_message", "manage_event"})
# Signs in the server's own account; it reaches nobody else.
UNGUARDED_TOOLS = frozenset({"start_google_auth"})

_ADDRESS = re.compile(r'[^\s<>",;:()\[\]\\@]+@[^\s<>",;:()\[\]\\@]+')
_RECIPIENT_HEADERS = ("To", "Cc", "Bcc")


@dataclass(frozen=True)
class OutboundGuard:
    recipients: FrozenSet[str]
    # None: every calendar whose events the login may change.
    calendars: Optional[FrozenSet[str]]
    gmail_dry_run: bool
    calendar_dry_run: bool
    # Whether a call may reach someone who is not on the list by naming them.
    others_if_named: bool = False


_guard: Optional[OutboundGuard] = None


def set_outbound_guard(guard: Optional[OutboundGuard]) -> None:
    """Set the guard for this process; None turns it off."""
    global _guard
    _guard = guard


def get_outbound_guard() -> Optional[OutboundGuard]:
    """Return the guard, or None when the server runs without one."""
    return _guard


def _read_addresses(name: str) -> FrozenSet[str]:
    entries = [e.strip().lower() for e in os.getenv(name, "").split(",") if e.strip()]
    for index, entry in enumerate(entries, start=1):
        if not _ADDRESS.fullmatch(entry):
            raise ValueError(f"{name}: entry {index} is not an email address")
    return frozenset(entries)


def _read_calendars() -> Optional[FrozenSet[str]]:
    if os.getenv(CALENDARS_ENV, "").strip() == ANY_CALENDAR:
        return None
    return _read_addresses(CALENDARS_ENV)


def _read_others_if_named() -> bool:
    value = os.getenv(OTHERS_ENV, "").strip().lower()
    if value not in {"", "refuse", "if-named"}:
        logger.warning(
            "%s is neither refuse nor if-named, so others stay refused", OTHERS_ENV
        )
    return value == "if-named"


def _read_dry_run(name: str) -> bool:
    value = os.getenv(name, "").strip().lower()
    if value not in {"", "on", "off"}:
        logger.warning("%s is neither on nor off, so dry run stays on", name)
    return value != "off"


def load_outbound_guard() -> OutboundGuard:
    """Read the guard's settings; ValueError on an entry that is not an address."""
    return OutboundGuard(
        recipients=_read_addresses(RECIPIENTS_ENV),
        calendars=_read_calendars(),
        gmail_dry_run=_read_dry_run(GMAIL_DRY_RUN_ENV),
        calendar_dry_run=_read_dry_run(CALENDAR_DRY_RUN_ENV),
        others_if_named=_read_others_if_named(),
    )


def is_tool_blocked(tool_name: str, tool: Any) -> bool:
    """Return True for a tool that changes something and does not pass the guard."""
    if _guard is None or tool_name in GUARDED_TOOLS | UNGUARDED_TOOLS:
        return False
    annotations = getattr(tool, "annotations", None)
    return getattr(annotations, "readOnlyHint", None) is not True


def _check_allowed(
    addresses: Iterable[str], allowed: FrozenSet[str], setting: str
) -> None:
    refused = sorted({a.strip().lower() for a in addresses} - allowed)
    if refused:
        raise UserInputError(
            f"Not done: {', '.join(refused)} not on this server's allow list. Only the "
            f"person who runs the server can change it ({setting})."
        )


def _check_people(
    addresses: Iterable[str],
    allowed: FrozenSet[str],
    confirmed: Optional[Iterable[str]],
) -> None:
    """Raise unless everyone is on the list or, where others may be named, named in this call."""
    others = sorted({a.strip().lower() for a in addresses} - allowed)
    if not (_guard and _guard.others_if_named):
        return _check_allowed(others, allowed, RECIPIENTS_ENV)
    unnamed = set(others) - {str(c).strip().lower() for c in confirmed or []}
    if unnamed:
        raise UserInputError(
            f"Not done: this would also reach {', '.join(others)}. Show the user exactly "
            "what goes out and to whom. Only after they approved that, repeat the call "
            "with confirmed_recipients set to these addresses."
        )


def _stop_dry_run(setting: str, preview: str) -> None:
    raise UserInputError(
        "Not done: dry run is on. Only the person who runs the server can turn it off "
        f"({setting}=off).\n\nPreview:\n{preview}"
    )


def refuse_attachments() -> None:
    """Refuse added attachments: they can read local files or contact any web address."""
    if _guard is not None:
        raise UserInputError("Not done: this server does not add attachments to mail.")


def _header_recipients(value: str) -> set[str]:
    """Return every address in a recipient header, including any inside a display name."""
    parsed = [address for _, address in getaddresses([value])]
    if not all(_ADDRESS.fullmatch(address) for address in parsed):
        raise UserInputError(
            "Not done: a recipient cannot be read, so it cannot be checked."
        )
    return {*parsed, *_ADDRESS.findall(value)}


def _decoded(value: Any) -> str:
    return str(make_header(decode_header(str(value))))


def _preview_message(message: Message, bcc: str) -> str:
    lines = [
        f"{name}: {_decoded(message[name])}"
        for name in ("From", "To", "Cc", "Subject")
        if message[name]
    ]
    if bcc:
        lines.append(f"Bcc: {_decoded(bcc)}")
    text = ""
    for part in message.walk():
        if part.get_filename():
            lines.append(f"Attachment: {_decoded(part.get_filename())}")
        elif part.get_content_type() == "text/plain" and not text:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
    return "\n".join([*lines, "", text])


def check_message(
    raw_message_b64: str,
    bcc: Optional[Iterable[str]],
    confirmed: Optional[Iterable[str]],
) -> None:
    """Raise unless the finished message may go out to everyone it names.

    ``bcc`` repeats the envelope-only recipients, which SMTP messages do not carry.
    ``confirmed`` are the people the caller named as approved by the user.
    """
    if _guard is None:
        return
    message = message_from_bytes(base64.urlsafe_b64decode(raw_message_b64))
    bcc_values = [str(v) for v in message.get_all("Bcc", [])] or list(bcc or [])
    values = [str(v) for h in _RECIPIENT_HEADERS for v in message.get_all(h, [])]
    recipients = {
        address
        for value in [*values, *(bcc or [])]
        for address in _header_recipients(value)
    }
    if not recipients:
        raise UserInputError("Not done: the message names no recipient.")
    _check_people(recipients, _guard.recipients, confirmed)
    if _guard.gmail_dry_run:
        _stop_dry_run(
            GMAIL_DRY_RUN_ENV, _preview_message(message, ", ".join(bcc_values))
        )


def check_calendars(calendar_ids: Iterable[str]) -> None:
    """Raise unless every calendar may be changed."""
    if _guard is not None and _guard.calendars is not None:
        _check_allowed(calendar_ids, _guard.calendars, CALENDARS_ENV)


def check_event(
    people: Iterable[str],
    calendar_ids: Iterable[str],
    confirmed: Optional[Iterable[str]],
    preview: Mapping[str, Any],
) -> None:
    """Raise unless an event change may reach everyone on the event.

    The allowed calendars are on the list too: their addresses are organizers and
    guests of their own events. So are ``calendar_ids``, the calendars being changed,
    which check_calendars has allowed. No other address the caller supplies is exempt.
    """
    if _guard is None:
        return
    own = {*calendar_ids, *(_guard.calendars or ())}
    allowed = _guard.recipients | {c.strip().lower() for c in own}
    _check_people(people, allowed, confirmed)
    if _guard.calendar_dry_run:
        _stop_dry_run(
            CALENDAR_DRY_RUN_ENV,
            "\n".join(f"{name}: {value}" for name, value in preview.items()),
        )
