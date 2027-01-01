"""help.md is what Jarvis knows about itself. These tests fail when it misses something new."""

from dataclasses import fields, replace
from zoneinfo import ZoneInfo

import pytest

from assistant.app import NEW_CHAT, Chat
from assistant.config import Limits, Owner
from assistant.help import HELP, help_text
from assistant.prompt import system_prompt
from assistant.tools import ToolContext, build_registry
from tests.fakes import ADA

# Limits that the owner never notices, so help.md doesn't mention them.
INTERNAL = {"wrap_up", "google_call", "max_rounds"}
# The words in help.md that describe each tool. A new tool needs both.
DESCRIBED = {
    "add_tab": "add a tab",
    "append_row": "add rows",
    "ask_choice": "buttons to choose",
    "cancel_schedule": "cancel",
    "change_cells": "change cells",
    "change_event": "change an event",
    "change_schedule": "move",
    "create_event": "Create events",
    "create_event_reminder": "Event reminder",
    "create_reminder": "Reminder",
    "create_sheet_check": "Sheet check",
    "create_sheet_file": "create a new Google Sheet",
    "delete_event": "delete an event",
    "forget": "forget",
    "list_events": "events in the shared calendars",
    "list_files": "shared Drive folder",
    "list_schedules": "list",
    "read_event": "an event's details",
    "read_file": "PDFs",
    "read_formulas": "formulas",
    "read_help": "This text",
    "read_sheet": "read",
    "remember": "remember",
    "undo_last_change": "Undo",
}


def test_every_tool_is_described():
    names = {schema["name"] for schema in build_registry().schemas()}
    assert names == set(DESCRIBED), "Describe the change in help.md, then update this list"
    assert [words for words in DESCRIBED.values() if words not in HELP] == []


def test_every_button_is_described():
    buttons = set(Chat(*[None] * 9)._actions) - {"choice"}  # a choice has its own words
    assert [b for b in buttons if f"**{b.capitalize()}**" not in HELP] == []


def test_help_names_the_time_zone():
    assert "Asia/Kolkata" in help_text(Limits(), Owner("Ada", ZoneInfo("Asia/Kolkata")))


def test_new_chat_command_is_described():
    assert any(command in HELP for command in NEW_CHAT if command.startswith("/"))


@pytest.mark.parametrize("name", [f.name for f in fields(Limits) if f.name not in INTERNAL])
def test_limits_come_from_the_settings(name):
    text = help_text(replace(Limits(), **{name: 98765}), ADA)
    assert "98765" in text
    assert "$" not in text


async def test_claude_reads_it_only_when_asked():
    ctx = ToolContext("r1", None, None, None, None, None, None, Limits(daily_runs=7), owner=ADA)
    outcome = await build_registry().call("read_help", {}, ctx)
    assert not outcome.is_error
    assert outcome.content == help_text(Limits(daily_runs=7), ADA)
    assert "read_help" in system_prompt(ADA) and HELP not in system_prompt(ADA)


def test_a_check_that_fails_for_another_reason_is_mentioned():
    assert "or if something else is wrong" in HELP


def test_it_stays_short():
    assert len(HELP) < 6000
