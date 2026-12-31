"""The pages in docs/ cover every setting and feature. These tests fail when one is missing."""

import re
from dataclasses import fields
from pathlib import Path

from assistant.config import Limits

ROOT = Path(__file__).parent.parent
SETTINGS = (ROOT / "docs" / "settings.md").read_text(encoding="utf-8")
VARIABLES = (ROOT / "infra" / "main" / "variables.tf").read_text(encoding="utf-8")
EXAMPLES = {"ada@example.com", "assistant@PROJECT_ID.iam.gserviceaccount.com"}


def rows(text: str) -> dict[str, list[str]]:
    """The other cells of each table row that starts with a name in backticks."""
    found = re.findall(r"^\| `([\w.]+)` \|(.*)\|$", text, re.MULTILINE)
    return {name: [cell.strip() for cell in cells.split(" | ")] for name, cells in found}


def test_every_setting_is_explained():
    names = set(re.findall(r'^variable "(\w+)"', VARIABLES, re.MULTILINE))
    assert names - set(rows(SETTINGS)) == set()


def test_every_limit_is_explained_with_its_default():
    shown = {name: cells[0] for name, cells in rows(SETTINGS).items() if name.startswith("limits.")}
    assert shown == {f"limits.{f.name}": str(f.default) for f in fields(Limits)}


def test_examples_hold_no_real_addresses():
    assert set(re.findall(r"[\w.+-]+@[\w.-]+\w", SETTINGS)) <= EXAMPLES
