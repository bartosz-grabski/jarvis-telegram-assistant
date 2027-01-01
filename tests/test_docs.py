"""The pages in docs/ cover every setting and feature. These tests fail when one is missing."""

import re
from dataclasses import fields
from pathlib import Path

import pytest

from assistant.calendars import NOT_SET_UP, SERVICE_OFF
from assistant.config import INSTRUCTION_LETTERS, Limits
from assistant.contents import MAX_TEXT
from assistant.event_tools import MOST_DAYS, MOST_MINUTES
from assistant.sheets import MAX_COLUMNS, MAX_ROWS
from assistant.tools import build_registry

ROOT = Path(__file__).parent.parent
SETTINGS = (ROOT / "docs" / "settings.md").read_text(encoding="utf-8")
FEATURES = (ROOT / "docs" / "features.md").read_text(encoding="utf-8")
VARIABLES = (ROOT / "infra" / "main" / "variables.tf").read_text(encoding="utf-8")
# The section of features.md that describes each tool. A new tool needs both.
TOOL_SECTIONS = {
    "list_files": "Google Sheets",
    "read_sheet": "Google Sheets",
    "change_cells": "Google Sheets",
    "append_row": "Google Sheets",
    "add_tab": "Google Sheets",
    "read_formulas": "Formulas and approval",
    "undo_last_change": "Undo",
    "read_file": "Files and photos",
    "create_reminder": "Reminders",
    "list_schedules": "Reminders",
    "change_schedule": "Reminders",
    "cancel_schedule": "Reminders",
    "create_sheet_check": "Sheet checks",
    "create_sheet_file": "Creating sheets",
    "list_events": "Google Calendar",
    "read_event": "Google Calendar",
    "create_event": "Google Calendar",
    "create_event_reminder": "Google Calendar",
    "change_event": "Google Calendar",
    "delete_event": "Google Calendar",
    "remember": "Remembered facts",
    "forget": "Remembered facts",
    "ask_choice": "Chats and questions",
    "read_help": "Chats and questions",
}
OTHER_SECTIONS = {"Personal instructions", "Limits", "Alerts and budget"}
PARTS = ("**Try it:**", "**Set up:**", "**Settings and limits:**", "**It can't:**")
PAGES = [ROOT / "README.md", ROOT / "infra" / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
EXAMPLES = {"ada@example.com", "assistant@PROJECT_ID.iam.gserviceaccount.com"}


def rows(text: str) -> dict[str, list[str]]:
    """The other cells of each table row that starts with a name in backticks."""
    found = re.findall(r"^\| `([\w.]+)` \|(.*)\|$", text, re.MULTILINE)
    return {name: [cell.strip() for cell in cells.split(" | ")] for name, cells in found}


def test_every_setting_is_explained_with_its_default():
    blocks = re.findall(r'^variable "(\w+)" \{\n(.*?)^\}', VARIABLES, re.MULTILINE | re.DOTALL)
    defaults = {}
    for name, block in blocks:
        default = re.search(r"^  default\s+= (.+)$", block, re.MULTILINE)
        defaults[name] = default[1] if default else "none"
    shown = {n: cells[0].strip("`") for n, cells in rows(SETTINGS).items() if "." not in n}
    assert shown == defaults


def test_every_limit_is_explained_with_its_default():
    shown = {name: cells[0] for name, cells in rows(SETTINGS).items() if name.startswith("limits.")}
    assert shown == {f"limits.{f.name}": str(f.default) for f in fields(Limits)}


@pytest.mark.parametrize("page", ["settings.md", "features.md"])
def test_examples_hold_no_real_addresses(page):
    text = (ROOT / "docs" / page).read_text(encoding="utf-8")
    assert set(re.findall(r"[\w.+-]+@[\w.-]+\w", text)) <= EXAMPLES


def sections(text: str) -> dict[str, str]:
    """The text under each second-level heading."""
    parts = re.split(r"^## (.+)$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_the_calendar_guide_quotes_what_jarvis_says():
    """Someone who looks for the message finds what to do."""
    calendar = sections(FEATURES)["Google Calendar"]
    closed = "I can't open calendar 1 in the settings"
    said = (ROOT / "src" / "assistant" / "calendars.py").read_text(encoding="utf-8")
    assert closed.replace("1", "{number}") in said
    for words in (NOT_SET_UP.partition(".")[0], SERVICE_OFF.rstrip("."), closed):
        assert f'"{words}"' in calendar


def test_the_guide_names_the_reminder_limits():
    calendar = sections(FEATURES)["Google Calendar"]
    assert f"up to {MOST_MINUTES // (7 * 24 * 60)} weeks before" in calendar
    assert f"up to {MOST_DAYS} days before" in calendar


def test_every_tool_has_a_section():
    assert {schema["name"] for schema in build_registry().schemas()} == set(TOOL_SECTIONS)
    assert set(sections(FEATURES)) == set(TOOL_SECTIONS.values()) | OTHER_SECTIONS


def test_every_section_has_the_same_parts():
    found = sections(FEATURES)
    assert found
    missing = [(name, p) for name, text in found.items() for p in PARTS if p not in text]
    assert missing == []


def anchors(page: Path) -> set[str]:
    """As GitHub makes them from the headings."""
    headings = re.findall(r"^#+ (.+)$", page.read_text(encoding="utf-8"), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def broken_links(pages: list[Path]) -> list[str]:
    broken = []
    for page in pages:
        for link in re.findall(r"\]\(([^)\s]+)\)", page.read_text(encoding="utf-8")):
            if link.startswith(("http:", "https:")):
                continue
            path, _, anchor = link.partition("#")
            target = (page.parent / path).resolve() if path else page
            if not target.exists() or (anchor and anchor not in anchors(target)):
                broken.append(f"{page.relative_to(page.parents[1])}: {link}")
    return broken


def test_links_between_pages_work():
    assert broken_links(PAGES) == []


def test_a_renamed_heading_is_noticed(tmp_path):
    page = tmp_path / "docs" / "page.md"
    page.parent.mkdir()
    page.write_text("## New name\n[old](#old-name) [new](#new-name) [gone](gone.md)")
    assert broken_links([page]) == ["docs/page.md: #old-name", "docs/page.md: gone.md"]


def test_numbers_in_features_match_the_code():
    numbers = {
        "Google Sheets": [f"{MAX_ROWS} rows", f"{MAX_COLUMNS} columns"],
        "Files and photos": [f"{MAX_TEXT:,} characters"],
        "Personal instructions": [f"{INSTRUCTION_LETTERS:,} characters"],
    }
    found = sections(FEATURES)
    assert [(n, t) for n, texts in numbers.items() for t in texts if t not in found[n]] == []
