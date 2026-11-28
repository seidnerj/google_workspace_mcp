"""Risk annotations advertised for tools with side effects (#1248)."""

import asyncio

import pytest

import gappsscript.apps_script_tools  # noqa: F401
import gcalendar.calendar_tools  # noqa: F401
import gchat.chat_tools  # noqa: F401
import gcontacts.contacts_tools  # noqa: F401
import gdocs.docs_tools  # noqa: F401
import gdrive.drive_tools  # noqa: F401
import gforms.forms_tools  # noqa: F401
import gmail.gmail_tools  # noqa: F401
import gsearch.search_tools  # noqa: F401
import gsheets.sheets_tools  # noqa: F401
import gslides.slides_tools  # noqa: F401
import gtasks.tasks_tools  # noqa: F401
from core.server import server

HINTS = ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint")


def _registered_tools():
    """Every registered tool, listed on a private loop (see test_skill_sync)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(server.list_tools())
    finally:
        loop.close()


@pytest.mark.parametrize("tool", _registered_tools(), ids=lambda tool: tool.name)
def test_every_tool_declares_title_and_all_hints(tool):
    """Clients and approval gates read these; a missing one misclassifies the tool."""
    assert tool.title, f"{tool.name} has no title"
    assert tool.annotations is not None, f"{tool.name} has no annotations"
    missing = [hint for hint in HINTS if getattr(tool.annotations, hint) is None]
    assert not missing, f"{tool.name} does not declare {missing}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "send_gmail_message",
        "manage_document_comment",
        "manage_spreadsheet_comment",
        "manage_presentation_comment",
    ],
)
async def test_tool_is_destructive(name):
    tool = await server.get_tool(name)
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, read_only, destructive, idempotent",
    [
        ("list_gmail_drafts", True, False, True),
        ("get_gmail_draft", True, False, True),
        ("update_gmail_draft", False, True, True),
        ("send_gmail_draft", False, True, False),
        ("delete_gmail_draft", False, True, True),
    ],
)
async def test_gmail_draft_lifecycle_hints(name, read_only, destructive, idempotent):
    annotations = (await server.get_tool(name)).annotations
    assert annotations.read_only_hint is read_only
    assert annotations.destructive_hint is destructive
    assert annotations.idempotent_hint is idempotent
    assert annotations.open_world_hint is True
