import asyncio
import json
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from googleapiclient.errors import HttpError

from assistant.config import Limits
from assistant.drive import Folder, NotInFolder
from assistant.models import CellChange, EditRecord, RowLabel
from assistant.sheets import (
    CellValue,
    SheetError,
    Sheets,
    _from_raw,
    _to_raw,
    describe_briefly,
    describe_edits,
)
from assistant.store import MemoryStore
from tests.fakes import PLANTS, FakeDrive, http_error, plant_sheets

TAB = "Sheet1"


class Clock:
    """Moves on a second at each look, so later edits are later."""

    now = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fake():
    return plant_sheets()


@pytest.fixture
def drive():
    drive = FakeDrive()
    drive.add(PLANTS, "Plants", "root")
    return drive


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def make(fake, drive, store, clock):
    def make(**limits) -> Sheets:
        return Sheets(fake, Folder(drive, "root", 15), store, Limits(**limits), clock)

    return make


@pytest.fixture
def sheets(make):
    return make()


def water(*rows: int, day: str = "2026-12-25", fake=None) -> list[CellChange]:
    return [CellChange(f"D{r}", fake.shown(PLANTS, TAB, f"D{r}"), day) for r in rows]


def swap_rows(fake, first: int, second: int) -> None:
    """As if the user had sorted the sheet."""
    cells = fake.files[PLANTS][TAB].cells
    order = {first: second, second: first}
    moved = {(order.get(r, r), c): cell for (r, c), cell in cells.items()}
    cells.clear()
    cells.update(moved)


def insert_row(fake, above: int) -> None:
    tab = fake.files[PLANTS][TAB]
    tab.cells = {(r + (r >= above), c): cell for (r, c), cell in tab.cells.items()}
    tab.rows += 1


def lose_answer():
    raise ConnectionError


def fail_once(monkeypatch, store, method: str, when=lambda *args: True, error=ConnectionError):
    """Make the first matching call of a store method fail, before it changes anything."""
    real = getattr(store, method)
    waiting = [error]

    async def call(*args, **kwargs):
        if waiting and when(*args):
            raise waiting.pop()
        return await real(*args, **kwargs)

    monkeypatch.setattr(store, method, call)


async def until(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, 5)


# Reading


async def test_read_marks_formulas_without_text(sheets):
    result = await sheets.read(PLANTS)
    assert "IF(" not in json.dumps(result)
    assert result["file"] == "Plants"
    assert result["tabs"] == [TAB] and result["tab"] == TAB
    assert result["truncated"] is False
    [row] = [r for r in result["rows"] if "A5" in r]
    assert row["A5"] == {"value": "Zamioculcas"}
    assert row["D5"] == {"value": "2026-11-30"}
    assert row["E5"] == {"value": "2026-12-30", "formula": True}
    assert "G5" not in row


async def test_read_keeps_trailing_space(sheets):
    result = await sheets.read(PLANTS, TAB, "A8")
    assert result["rows"] == [{"A8": {"value": "Philodendron "}}]


async def test_read_marks_formula_with_blank_result(sheets, fake):
    fake.put(PLANTS, TAB, "B4", '=IF(TRUE;"";1)', "")
    result = await sheets.read(PLANTS, TAB, "B4:B4")
    assert result["rows"] == [{"B4": {"value": "", "formula": True}}]


@pytest.mark.parametrize(
    ("cell_range", "names"),
    [
        ("A4:A5", ["A4", "A5"]),
        ("A11:A", ["A11", "A12"]),
        ("G:G", []),
        ("A12:A500", ["A12"]),
        ("A50:B60", []),
        ("3:3", ["A3", "B3", "C3", "D3", "E3", "F3", "H3"]),
    ],
)
async def test_read_range(sheets, cell_range, names):
    result = await sheets.read(PLANTS, TAB, cell_range)
    assert [name for row in result["rows"] for name in row] == names
    assert not result["truncated"]


async def test_read_is_limited_to_200_rows_and_40_columns(sheets, fake):
    fake.add_tab(PLANTS, "Rows", rows=1000)
    fake.put(PLANTS, "Rows", "A200", "in")
    assert not (await sheets.read(PLANTS, "Rows"))["truncated"]
    fake.put(PLANTS, "Rows", "A900", "out")
    result = await sheets.read(PLANTS, "Rows")
    assert result["rows"] == [{"A200": {"value": "in"}}] and result["truncated"]
    assert (await sheets.read(PLANTS, "Rows", "A900"))["rows"] == [{"A900": {"value": "out"}}]

    fake.add_tab(PLANTS, "Columns", columns=60)
    fake.put(PLANTS, "Columns", "AN1", "in")
    fake.put(PLANTS, "Columns", "AO1", "out")
    result = await sheets.read(PLANTS, "Columns")
    assert result["rows"] == [{"AN1": {"value": "in"}}] and result["truncated"]


async def test_read_stops_before_a_huge_answer(sheets, fake):
    fake.add_tab(PLANTS, "Long")
    for row in range(1, 6):
        fake.put(PLANTS, "Long", f"A{row}", "x" * 40_000)
    result = await sheets.read(PLANTS, "Long")
    assert len(result["rows"]) == 2 and result["truncated"]


async def test_read_errors_can_be_shown(sheets, drive):
    with pytest.raises(SheetError, match="no tab named Nope.*Sheet1"):
        await sheets.read(PLANTS, "Nope")
    for bad in ("D5:", ":D5", "Sheet1!D5", "D12:D4"):
        with pytest.raises(SheetError):
            await sheets.read(PLANTS, TAB, bad)
    drive.add("doc", "Notes", "root", "application/vnd.google-apps.document")
    await sheets._folder.refresh()
    with pytest.raises(SheetError, match="not a Google Sheet"):
        await sheets.read("doc")


async def test_file_outside_the_folder_is_refused(sheets, fake):
    fake.add_tab("other", "Sheet1")
    with pytest.raises(NotInFolder):
        await sheets.read("other")
    with pytest.raises(NotInFolder):
        await sheets.cells("other", TAB, ["A1"])
    result = await sheets.change("r1", "other", TAB, [CellChange("A1", "", "x")])
    assert result.status == "conflict" and fake.writes == []


async def test_cells_give_shown_and_raw_values(sheets):
    found = await sheets.cells(PLANTS, TAB, ["A11:A", "E11:E", "D5", "G4:G", "A50"])
    assert found == {
        "A11": CellValue("Ficus lyrata", "Ficus lyrata"),
        "A12": CellValue("Aloes", "Aloes"),
        "E11": CellValue("2026-12-27", 46383),
        "E12": CellValue("2026-12-31", 46387),
        "D5": CellValue("2026-11-30", 46356),
    }


# Changing


async def test_change_writes_and_logs(sheets, store, fake):
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("D5", "2026-11-30", "2026-12-25")])
    assert r.status == "applied"
    [e] = await store.edits_for_run("r1")
    assert (e.cell, e.old_raw, e.new_input, e.status) == ("D5", "46356", "2026-12-25", "applied")
    assert (e.new_raw, e.group_id, e.file_name, e.tab) == ("46381", r.group_id, "Plants", TAB)
    assert fake.writes == [("D5", "2026-12-25")]
    assert '"2026-11-30" -> "2026-12-25"' in r.detail


async def test_conflict_writes_nothing(sheets, fake, store):
    r = await sheets.change(
        "r1",
        PLANTS,
        TAB,
        [CellChange("D4", "2026-12-18", "2026-12-25"), CellChange("D5", "wrong", "2026-12-25")],
    )
    assert r.status == "conflict" and fake.writes == []
    assert "D5" in r.detail and "2026-11-30" in r.detail
    assert await store.edits_for_run("r1") == []


async def test_a_value_read_as_a_date_is_reported(sheets, fake):
    fake.add_tab(PLANTS, "Treningi")
    r = await sheets.append_row("r1", PLANTS, "Treningi", ["2026-12-25", "7.5"])
    assert r.status == "applied"
    assert 'B1: "" -> "2026-05-07"' in r.detail
    assert 'B1 now shows "2026-05-07", not "7.5"' in r.detail
    assert "A1 now shows" not in r.detail


async def test_shown_values_in_another_format_are_reported_as_shown(sheets, fake):
    fake.date_format = "%d.%m.%Y"
    r = await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    assert '"30.11.2026" -> "25.12.2026"' in r.detail and "now shows" not in r.detail


async def test_change_is_applied_when_it_cannot_be_read_back(sheets, fake, store):
    def stop_reading():
        fake.error = http_error(503)

    fake.after_write = stop_reading
    r = await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    assert r.status == "applied" and "couldn't read it back" in r.detail
    assert '-> "2026-12-25"' in r.detail
    assert [e.status for e in await store.edits_for_run("r1")] == ["applied"]


async def test_change_records_the_shown_text_and_the_row(sheets, fake, store):
    await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    await sheets.change("r2", PLANTS, TAB, [CellChange("A5", "Zamioculcas", "ZZ")])
    [watered] = await store.edits_for_run("r1")
    [renamed] = await store.edits_for_run("r2")
    assert (watered.old_shown, watered.row) == ("2026-11-30", RowLabel("A5", "Zamioculcas"))
    # The label is a cell outside the edit, and never a formula.
    assert renamed.row == RowLabel("D5", "2026-12-25")


async def test_outer_spaces_are_not_a_conflict(sheets):
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("A8", "Philodendron", "Filodendron")])
    assert r.status == "applied"


@pytest.mark.parametrize(
    ("tab", "changes"),
    [
        ("Nope", [CellChange("D5", "2026-11-30", "x")]),
        (TAB, []),
        (TAB, [CellChange("D5:D6", "2026-11-30", "x")]),
        (TAB, [CellChange("D5", "2026-11-30", "x"), CellChange("D5", "2026-11-30", "y")]),
        (TAB, [CellChange("D13", "", "x")]),  # below the last row
        (TAB, [CellChange("C1", "", "x")]),  # inside the merged title
    ],
)
async def test_unusable_change_writes_nothing(sheets, fake, tab, changes):
    r = await sheets.change("r1", PLANTS, tab, changes)
    assert r.status == "conflict" and r.detail and fake.writes == []


async def test_first_cell_of_a_merge_can_be_changed(sheets, fake):
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("A1", " ", "Plants")])
    assert r.status == "applied" and fake.shown(PLANTS, TAB, "A1") == "Plants"


async def test_formula_needs_approval(sheets, fake, store):
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("E5", "2026-12-30", "2027-01-05")])
    assert r.status == "needs_approval" and fake.writes == []
    assert r.pending_id and "E5" in r.detail
    assert await store.edits_for_run("r1") == []


@pytest.mark.parametrize("new", ["=SUM(D4:D5)", " =1", "+D4"])
async def test_writing_a_formula_needs_approval(sheets, fake, new):
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("G5", "", new)])
    assert r.status == "needs_approval" and fake.writes == []


# Approving


async def ask(sheets) -> str:
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("E5", "2026-12-30", "2027-01-05")])
    return r.pending_id


async def test_approve_twice_writes_once(sheets, fake, store):
    pending_id = await ask(sheets)
    results = await asyncio.gather(
        sheets.approve("r2", pending_id), sheets.approve("r3", pending_id)
    )
    assert [r.status for r in results] == ["applied", "conflict"]
    assert "already handled or expired" in results[1].detail
    assert fake.writes == [("E5", "2027-01-05")]
    [edit] = await store.edits_for_run("r2")
    assert edit.old_raw.startswith("=IF(")


async def test_approve_rechecks_value(sheets, fake):
    pending_id = await ask(sheets)
    fake.put(PLANTS, TAB, "E5", "2027-02-01")
    r = await sheets.approve("r2", pending_id)
    assert r.status == "conflict" and fake.writes == []


async def test_approve_refuses_if_the_formula_changed(sheets, fake):
    pending_id = await ask(sheets)
    fake.put(PLANTS, TAB, "E5", "=D5+1", date(2026, 12, 30))  # still shows the same
    r = await sheets.approve("r2", pending_id)
    assert r.status == "conflict" and "formula in E5" in r.detail and fake.writes == []


async def test_approve_refuses_a_moved_row(sheets, fake):
    fake.put(PLANTS, TAB, "E4", "=D4+1", date(2026, 12, 30))  # shows the same as E5
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("E5", "2026-12-30", "2027-01-05")])
    assert 'row 5: "Zamioculcas"' in r.detail
    swap_rows(fake, 4, 5)
    r = await sheets.approve("r2", r.pending_id)
    assert r.status == "conflict" and "Zamioculcas" in r.detail and fake.writes == []


@pytest.mark.parametrize("case", ["applied", "conflict", "error"])
async def test_approve_finishes_the_claim(sheets, fake, store, clock, case):
    pending_id = await ask(sheets)
    if case == "conflict":
        fake.put(PLANTS, TAB, "E5", "2027-02-01")
    if case == "error":
        fake.error = http_error(503)
        with pytest.raises(HttpError):
            await sheets.approve("r2", pending_id)
    else:
        assert (await sheets.approve("r2", pending_id)).status == case
    assert await store.unfinished_claims(clock(), 0) == []


async def test_approve_succeeds_when_the_claim_is_not_finished(sheets, store, monkeypatch):
    pending_id = await ask(sheets)
    fail_once(monkeypatch, store, "finish_claim")
    assert (await sheets.approve("r2", pending_id)).status == "applied"


async def test_approve_after_the_tab_is_gone(sheets, fake):
    pending_id = await ask(sheets)
    fake.files[PLANTS] = {}
    fake.add_tab(PLANTS, "Renamed")
    assert (await sheets.approve("r2", pending_id)).status == "conflict"


async def test_approval_expires(sheets, fake, clock):
    pending_id = await ask(sheets)
    clock.now += timedelta(hours=24)
    assert (await sheets.approve("r2", pending_id)).status == "conflict"
    assert fake.writes == []


async def test_cancelled_change_cannot_be_approved(sheets, fake):
    pending_id = await ask(sheets)
    assert await sheets.cancel(pending_id)
    assert not await sheets.cancel(pending_id)
    assert (await sheets.approve("r2", pending_id)).status == "conflict"
    assert fake.writes == []


# Undo


async def test_undo_restores_whole_group_once(sheets, fake, store):
    first = await sheets.change("r1", PLANTS, TAB, [CellChange("G4", "", "note")])
    before = {f"D{r}": fake.raw(PLANTS, TAB, f"D{r}") for r in range(4, 13)}
    group = await sheets.change("r2", PLANTS, TAB, water(*range(4, 13), fake=fake))

    r = await sheets.undo("r3")
    assert (r.status, r.group_id) == ("applied", group.group_id)
    assert {c: fake.raw(PLANTS, TAB, c) for c in before} == before
    assert fake.shown(PLANTS, TAB, "D5") == "2026-11-30"
    assert {e.status for e in await store.edits_for_run("r2")} == {"undone"}
    assert {e.status for e in await store.edits_for_run("r3")} == {"undone"}

    r = await sheets.undo("r4")
    assert (r.status, r.group_id) == ("applied", first.group_id)
    assert fake.raw(PLANTS, TAB, "G4") == ""
    r = await sheets.undo("r5")
    assert r.status == "conflict" and "nothing to undo" in r.detail


async def test_undo_restores_a_formula(sheets, fake):
    formula = fake.raw(PLANTS, TAB, "E5")
    await sheets.approve("r2", await ask(sheets))
    assert (await sheets.undo("r3")).status == "applied"
    assert fake.raw(PLANTS, TAB, "E5") == formula


async def test_undo_refuses_if_cell_changed(sheets, fake, store):
    await sheets.change("r1", PLANTS, TAB, water(4, 5, 6, fake=fake))
    fake.put(PLANTS, TAB, "D5", "2026-12-24")
    fake.writes.clear()
    r = await sheets.undo("r2")
    assert r.status == "conflict" and "D5" in r.detail and fake.writes == []
    assert fake.shown(PLANTS, TAB, "D4") == "2026-12-25"
    assert {e.status for e in await store.edits_for_run("r1")} == {"applied"}


async def test_failed_undo_can_be_tried_again(sheets, fake):
    await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    fake.write_error = http_error(500)
    assert (await sheets.undo("r2")).status == "failed"
    fake.write_error = None
    assert (await sheets.undo("r3")).status == "applied"
    assert fake.shown(PLANTS, TAB, "D5") == "2026-11-30"


async def test_undo_refuses_moved_rows(sheets, fake):
    await sheets.change("r1", PLANTS, TAB, water(4, 5, fake=fake))
    swap_rows(fake, 4, 5)
    fake.writes.clear()
    r = await sheets.undo("r2")
    assert r.status == "conflict" and "Monstera deliciosa" in r.detail and fake.writes == []
    swap_rows(fake, 4, 5)
    r = await sheets.undo("r3")
    assert r.status == "applied"
    assert "D4 (Monstera deliciosa), D5 (Zamioculcas)" in r.detail


async def test_undo_refuses_after_an_inserted_row(sheets, fake):
    fake.put(PLANTS, TAB, "D4", "2026-12-25")
    await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    insert_row(fake, above=4)
    fake.writes.clear()
    r = await sheets.undo("r2")
    assert r.status == "conflict" and fake.writes == []


async def test_undo_says_when_the_format_is_still_wrong(sheets, fake):
    fake.put(PLANTS, TAB, "G4", 7)
    await sheets.change("r1", PLANTS, TAB, [CellChange("G4", "7", "2026-12-25")])
    r = await sheets.undo("r2")
    assert r.status == "applied" and fake.raw(PLANTS, TAB, "G4") == 7
    assert 'G4 now shows "1900-01-06", not "7"' in r.detail and "format" in r.detail


async def test_undo_with_the_right_format_has_no_warning(sheets, fake):
    await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    assert "now shows" not in (await sheets.undo("r2")).detail


async def test_undo_goes_past_an_added_tab_and_says_it_stays(sheets, fake):
    await sheets.change("r1", PLANTS, TAB, water(10, fake=fake))
    await sheets.add_tab("r2", PLANTS, "Treningi", ["data"])
    await sheets.append_row("r2", PLANTS, "Treningi", ["2026-12-25"])
    assert (await sheets.undo("r3")).status == "applied"
    assert fake.raw(PLANTS, "Treningi", "A2") == ""
    r = await sheets.undo("r4")
    assert r.status == "applied" and "tab Treningi" in r.detail and "stays" in r.detail
    assert fake.shown(PLANTS, TAB, "D10") == "2026-12-22"


async def leave_unknown(sheets, fake, action) -> None:
    """Run the action so that it lands in the sheet but can't be checked."""

    def lose_connection():
        fake.error = http_error(503)
        raise ConnectionError

    fake.after_write = lose_connection
    assert (await action).status == "unknown"
    fake.after_write, fake.error = (lambda: None), None


async def test_undo_settles_a_newer_unknown_change(sheets, fake):
    await sheets.change("r1", PLANTS, TAB, water(4, fake=fake))
    await leave_unknown(sheets, fake, sheets.change("r2", PLANTS, TAB, water(5, fake=fake)))
    assert (await sheets.undo("r3")).status == "applied"
    assert fake.shown(PLANTS, TAB, "D5") == "2026-11-30"
    assert fake.shown(PLANTS, TAB, "D4") == "2026-12-25"


@pytest.mark.parametrize(
    ("found", "words"), [("2026-01-01", "can't tell"), ("2026-11-30", "never saved")]
)
async def test_undo_leaves_older_changes_when_the_newest_is_unclear(sheets, fake, found, words):
    await sheets.change("r1", PLANTS, TAB, water(4, fake=fake))
    await leave_unknown(sheets, fake, sheets.change("r2", PLANTS, TAB, water(5, fake=fake)))
    fake.put(PLANTS, TAB, "D5", found)
    fake.writes.clear()
    r = await sheets.undo("r3")
    assert r.status == "conflict" and "D5" in r.detail and words in r.detail
    assert fake.writes == []


@pytest.mark.parametrize("unknown", [True, False])
async def test_undo_goes_past_a_change_only_when_told(sheets, fake, unknown):
    await sheets.change("r1", PLANTS, TAB, water(4, fake=fake))
    change = sheets.change("r2", PLANTS, TAB, water(5, fake=fake))
    await (leave_unknown(sheets, fake, change) if unknown else change)
    fake.put(PLANTS, TAB, "D5", "2026-01-01")
    for _ in range(2):
        r = await sheets.undo("r3")
        assert r.status == "conflict" and "D5" in r.detail and r.group_id
    assert (await sheets.undo("r4", skip="another")).status == "conflict"
    assert (await sheets.undo("r4", skip=r.group_id)).status == "applied"
    assert fake.shown(PLANTS, TAB, "D4") == "2026-12-18"
    assert fake.shown(PLANTS, TAB, "D5") == "2026-01-01"
    assert "nothing to undo" in (await sheets.undo("r5", skip=r.group_id)).detail


async def test_undo_after_an_unknown_undo_that_worked(sheets, fake, store):
    await sheets.change("r1", PLANTS, TAB, water(4, fake=fake))
    await sheets.change("r2", PLANTS, TAB, water(5, fake=fake))
    await leave_unknown(sheets, fake, sheets.undo("r3"))
    fake.writes.clear()
    r = await sheets.undo("r4")
    assert r.status == "applied" and "had already worked" in r.detail and "D5" in r.detail
    assert fake.writes == []
    assert [e.status for e in await store.edits_for_run("r2")] == ["undone"]
    assert (await sheets.undo("r5")).status == "applied"
    assert fake.shown(PLANTS, TAB, "D4") == "2026-12-18"


@pytest.mark.parametrize("error", [ConnectionError, asyncio.CancelledError])
@pytest.mark.parametrize("report_first", [True, False])
async def test_undo_interrupted_after_its_claim(
    sheets, fake, store, monkeypatch, error, report_first
):
    await sheets.change("r1", PLANTS, TAB, water(4, fake=fake))
    await sheets.change("r2", PLANTS, TAB, water(5, fake=fake))
    real = store.claim_undo

    async def claim_then_stop(*args):
        await real(*args)
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(store, "claim_undo", claim_then_stop)
        with pytest.raises(error):
            await sheets.undo("r3")
    if report_first:
        assert await sheets.outcome("r3") == "Not undone: Plants, Sheet1: D5"
    assert (await sheets.undo("r4")).status == "applied"
    assert fake.shown(PLANTS, TAB, "D5") == "2026-11-30"
    assert fake.shown(PLANTS, TAB, "D4") == "2026-12-25"


async def test_undos_of_one_run_have_their_own_groups(sheets, fake, store):
    await sheets.change("r1", PLANTS, TAB, water(4, fake=fake))
    await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    await sheets.undo("r2")
    await sheets.undo("r2")
    assert len({e.group_id for e in await store.edits_for_run("r2")}) == 2


@pytest.mark.parametrize(
    "value",
    ["", 46356, 2.5, True, False, "=A1+1", "Philodendron ", "2026-12-25", "46356", "3,5", "true",
     "NaN", "'quoted", "+48 600", " 5", "[1]"],
)  # fmt: skip
async def test_any_value_is_restored_exactly(sheets, fake, value):
    if value != "":
        text = isinstance(value, str) and not value.startswith("=")
        fake.put(PLANTS, TAB, "G5", "'" + value if text else value)
    assert fake.raw(PLANTS, TAB, "G5") == value
    shown = fake.shown(PLANTS, TAB, "G5")
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("G5", shown, "new")])
    if r.status == "needs_approval":
        r = await sheets.approve("r1", r.pending_id)
    assert r.status == "applied"
    assert (await sheets.undo("r2")).status == "applied"
    restored = fake.raw(PLANTS, TAB, "G5")
    assert restored == value and type(restored) is type(value)


def test_raw_text_tells_numbers_from_text():
    assert _to_raw(5) != _to_raw("5")
    assert _from_raw(_to_raw(5)) == 5
    assert _from_raw(_to_raw("5")) == "'5"


# Adding rows and tabs


async def test_append_uses_first_empty_row(sheets, fake, store):
    # The tab has 12 rows, all used, so a row is added.
    r = await sheets.append_row("r1", PLANTS, TAB, ["Paproć", "", "", "2026-12-25"])
    assert r.status == "applied"
    assert fake.writes == [("A13", "Paproć"), ("D13", "2026-12-25")]
    assert [e.old_raw for e in await store.edits_for_run("r1")] == ["", ""]
    assert (await sheets.undo("r2")).status == "applied"
    assert fake.raw(PLANTS, TAB, "A13") == ""


async def test_append_names_formula_columns_left_empty(sheets, fake):
    r = await sheets.append_row("r1", PLANTS, TAB, ["Kaktus", "", "", "2026-12-01"])
    assert r.status == "applied"
    assert "Row 12 has formulas in columns B, C, E, H" in r.detail and "row 13" in r.detail


async def test_append_does_not_name_columns_that_are_filled(sheets, fake):
    fake.add_tab(PLANTS, "Sums")
    for row, result in ((1, "1"), (2, "")):
        fake.put(PLANTS, "Sums", f"B{row}", "=X", result)
        fake.put(PLANTS, "Sums", f"C{row}", "=Y", result)
    r = await sheets.append_row("r1", PLANTS, "Sums", ["x"])
    assert r.status == "applied" and "formulas" not in r.detail


async def test_append_in_new_tab_starts_at_row_1_then_2(sheets, fake):
    fake.add_tab(PLANTS, "Empty")
    await sheets.append_row("r1", PLANTS, "Empty", ["a"])
    await sheets.append_row("r1", PLANTS, "Empty", ["b"])
    assert fake.writes == [("A1", "a"), ("A2", "b")]


async def test_append_skips_gaps_and_ignores_blank_formulas(sheets, fake):
    fake.add_tab(PLANTS, "Gap")
    fake.put(PLANTS, "Gap", "A1", "title")
    fake.put(PLANTS, "Gap", "A3", "header")
    fake.put(PLANTS, "Gap", "B4", '=IF(A4="";"";1)', "")
    r = await sheets.append_row("r1", PLANTS, "Gap", ["x"])
    assert r.status == "applied" and fake.writes == [("A4", "x")]


async def test_two_appends_at_once_use_two_rows(sheets, fake):
    fake.add_tab(PLANTS, "Log")
    await asyncio.gather(*(sheets.append_row("r1", PLANTS, "Log", [v]) for v in "ab"))
    assert sorted(cell for cell, _ in fake.writes) == ["A1", "A2"]


async def test_append_formula_is_checked_again_on_approval(sheets, fake):
    r = await sheets.append_row("r1", PLANTS, TAB, ["=1+1"])
    assert r.status == "needs_approval" and fake.files[PLANTS][TAB].rows == 12
    assert (await sheets.approve("r2", r.pending_id)).status == "applied"
    assert fake.writes == [("A13", "=1+1")]


async def test_append_nothing(sheets, fake):
    assert (await sheets.append_row("r1", PLANTS, TAB, ["", " "])).status == "conflict"
    assert fake.writes == []


async def test_add_tab_is_logged_but_not_undoable(sheets, fake, store):
    r = await sheets.add_tab("r1", PLANTS, "Treningi", ["data", "typ", "=x"])
    assert r.status == "applied" and "Undo can't remove" in r.detail
    assert [fake.raw(PLANTS, "Treningi", c) for c in ("A1", "B1", "C1")] == ["data", "typ", "=x"]
    [edit] = await store.edits_for_run("r1")
    assert (edit.tab, edit.cell, edit.status) == ("Treningi", "", "applied")
    r = await sheets.undo("r2")
    assert r.status == "conflict" and "Treningi" in r.detail
    assert "Treningi" in fake.files[PLANTS]


async def test_add_tab_refuses_a_used_or_blank_name(sheets, fake):
    assert (await sheets.add_tab("r1", PLANTS, "sheet1", ["a"])).status == "conflict"
    assert (await sheets.add_tab("r1", PLANTS, " ", ["a"])).status == "conflict"
    assert list(fake.files[PLANTS]) == [TAB]


# Failures


async def test_read_error_before_writing_is_raised(sheets, fake, store):
    fake.error = http_error(503)
    with pytest.raises(HttpError):
        await sheets.change("r1", PLANTS, TAB, [CellChange("D5", "2026-11-30", "x")])
    assert await store.edits_for_run("r1") == []


async def test_refused_write_is_failed(sheets, fake, store):
    fake.write_error = http_error(400)
    r = await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    assert r.status == "failed"
    assert [e.status for e in await store.edits_for_run("r1")] == ["failed"]
    assert (await sheets.undo("r2")).status == "conflict"


async def test_lost_answer_is_checked_in_the_sheet(sheets, fake, store):
    fake.after_write = lose_answer
    r = await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    assert r.status == "applied"
    [edit] = await store.edits_for_run("r1")
    assert (edit.status, edit.new_raw) == ("applied", "46381")


async def test_lost_answer_with_another_date_format(sheets, fake, store):
    fake.date_format = "%d.%m.%Y"
    fake.after_write = lose_answer
    assert (await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))).status == "applied"
    assert [e.status for e in await store.edits_for_run("r1")] == ["applied"]


@pytest.mark.parametrize("answer_lost", [False, True])
async def test_saved_change_is_applied_when_the_log_fails(
    sheets, fake, store, monkeypatch, answer_lost
):
    fake.add_tab(PLANTS, "Log")
    if answer_lost:
        fake.after_write = lose_answer
    fail_once(monkeypatch, store, "save_edit", lambda edit: edit.status == "applied")
    r = await sheets.append_row("r1", PLANTS, "Log", ["a"])
    assert r.status == "applied"
    assert [e.status for e in await store.edits_for_run("r1")] == ["writing"]
    assert [e.status for e in await sheets.reconcile("r1")] == ["applied"]


async def test_write_that_cannot_be_checked_is_unknown(sheets, fake, store):
    def lose_connection():
        fake.error = http_error(503)
        raise ConnectionError

    fake.after_write = lose_connection
    r = await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    assert r.status == "unknown" and "D5" in r.detail
    assert [e.status for e in await store.edits_for_run("r1")] == ["unknown"]


async def test_write_still_running_is_not_called_failed(make, fake):
    release = threading.Event()
    fake.before_write = lambda: release.wait(5)
    try:
        r = await make(google_call=0.05).change("r1", PLANTS, TAB, water(5, fake=fake))
        assert r.status == "unknown"
    finally:
        release.set()


def writing(cell: str, old_raw: str, new: str, id: str = "e1") -> EditRecord:
    at = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
    return EditRecord(
        id, "r1", "g1", PLANTS, "Plants", TAB, cell, old_raw, new, None, "writing", at
    )


async def test_reconcile_after_interrupted_write(sheets, store, fake):
    await store.save_edit(writing("D4", "46374", "2026-12-25", "e1"))
    await store.save_edit(writing("D5", "46356", "2026-12-25", "e2"))
    await store.save_edit(writing("D6", "46376", "2026-12-25", "e3"))
    fake.put(PLANTS, TAB, "D4", "2026-12-25")  # written
    fake.put(PLANTS, TAB, "D6", "2026-01-01")  # neither old nor new
    settled = await sheets.reconcile("r1")
    assert [e.status for e in settled] == ["applied", "failed", "unknown"]
    assert settled[0].new_raw == "46381"
    assert await store.edits_for_run("r1") == settled
    assert await sheets.reconcile("r1") == []


async def test_reconcile_does_not_judge_a_moved_row(sheets, store, fake):
    edit = writing("D5", "46356", "2026-12-25")
    edit.row = RowLabel("A5", "Zamioculcas")
    await store.save_edit(edit)
    fake.put(PLANTS, TAB, "D4", "2026-12-25")
    swap_rows(fake, 4, 5)
    assert [e.status for e in await sheets.reconcile("r1")] == ["unknown"]


async def test_reconcile_with_read_error_is_unknown(sheets, store, fake):
    await store.save_edit(writing("D5", "46356", "2026-12-25"))
    fake.error = http_error(503)
    assert [e.status for e in await sheets.reconcile("r1")] == ["unknown"]


async def interrupt(sheets, fake, action) -> threading.Event:
    """Cancel the action while its write is running. Set the result to let the write finish."""
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        release.wait(5)

    fake.before_write = hold
    task = asyncio.create_task(action)
    await until(started)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return release


async def test_reconcile_waits_for_a_write_in_flight(sheets, store, fake):
    release = await interrupt(sheets, fake, sheets.change("r1", PLANTS, TAB, water(5, fake=fake)))
    reconcile = asyncio.create_task(sheets.reconcile("r1"))
    await asyncio.sleep(0.05)
    assert not reconcile.done()
    release.set()
    assert [e.status for e in await reconcile] == ["applied"]
    assert fake.shown(PLANTS, TAB, "D5") == "2026-12-25"


@pytest.mark.parametrize("lands", [True, False])
async def test_reconcile_after_interrupted_undo(sheets, store, fake, lands):
    await sheets.change("r1", PLANTS, TAB, water(5, fake=fake))
    release = await interrupt(sheets, fake, sheets.undo("r2"))
    fake.write_error = None if lands else http_error(500)
    release.set()
    settled = await sheets.reconcile("r2")
    assert [e.status for e in settled] == ["undone" if lands else "failed"]
    # An undo that didn't land can be tried again.
    assert [e.status for e in await store.edits_for_run("r1")] == ["undone" if lands else "applied"]


@pytest.mark.parametrize("lands", [True, False])
async def test_reconcile_after_interrupted_tab(sheets, fake, lands):
    release = await interrupt(sheets, fake, sheets.add_tab("r1", PLANTS, "Treningi", ["data"]))
    fake.write_error = None if lands else http_error(500)
    release.set()
    assert [e.status for e in await sheets.reconcile("r1")] == ["applied" if lands else "failed"]


# Reports


async def test_outcome_lists_what_a_run_did(sheets, fake):
    assert await sheets.outcome("r1") == "No files were changed."
    await sheets.change("r1", PLANTS, TAB, water(4, 5, fake=fake))
    assert await sheets.outcome("r1") == "Saved: Plants, Sheet1: D4, D5"
    await sheets.undo("r2")
    assert await sheets.outcome("r2") == "Undone: Plants, Sheet1: D4, D5"
    assert await sheets.outcome("r1") == "No files were changed."


async def test_outcome_says_when_it_could_not_check(sheets, store, monkeypatch):
    async def fail(run_id):
        raise ConnectionError

    monkeypatch.setattr(store, "edits_for_run", fail)
    assert "Please check the sheet" in await sheets.outcome("r1")


def test_report_leaves_out_a_failure_that_a_second_try_fixed():
    def edit(id, cell, status):
        at = datetime(2026, 12, 25, tzinfo=UTC)
        return EditRecord(id, "r", "g", PLANTS, "Plants", TAB, cell, "", "", None, status, at)

    edits = [edit("1", "D4", "failed"), edit("2", "D4", "applied"), edit("3", "D5", "failed")]
    assert describe_edits(edits) == "Saved: Plants, Sheet1: D4\nNot saved: Plants, Sheet1: D5"
    assert describe_edits([edit("undo:1", "D4", "failed")]) == "Not undone: Plants, Sheet1: D4"
    # The brief form still lists every cell when something wasn't saved.
    assert describe_briefly(edits) == describe_edits(edits)


@pytest.mark.parametrize(
    ("cells", "names", "said"),
    [
        (["D4", "F4"], {4: "Monstera"}, "Monstera"),
        (["D4", "D4"], {4: "Monstera"}, "Monstera"),  # corrected: still one change
        (["D4", "D5", "D6"], {4: "Monstera", 5: "Cactus", 6: "Fern"}, "Monstera, Cactus, Fern"),
        (["D4", "D5"], {4: "Fern", 5: "Fern"}, "Fern, Fern"),
        (["D4", "D5", "D6", "D7"], {n: "Fern" for n in range(4, 8)}, "4 rows"),
        (["A9", "B9", "C9"], {}, "1 row"),  # a new row has no other text
        (["D4", "A9"], {4: "Monstera"}, "2 rows"),
        (["D4"], {4: "x" * 60}, "x" * 50 + "..."),
    ],
)
def test_brief_report_names_the_rows(cells, names, said):
    at = datetime(2026, 12, 25, tzinfo=UTC)
    edits = []
    for number, cell in enumerate(cells):
        name = names.get(int(cell[1:]))
        label = RowLabel(f"A{cell[1:]}", name) if name else None
        edit = EditRecord(
            str(number), "r", "g", PLANTS, "Plants", TAB, cell, "", "", None, "applied", at
        )
        edits.append(replace(edit, row=label))
    assert describe_briefly(edits) == f"Saved in Plants: {said}."


# Cells filled by a formula in another cell, such as ARRAYFORMULA. Google shows a value there, but
# gives no content for it (tried on a real sheet, 2026-12-27).


def fill(fake) -> None:
    fake.put(PLANTS, TAB, "G4", "=ARRAYFORMULA(C4:C5*2)", 14)
    fake.put(PLANTS, TAB, "G5", "", 28)


async def test_typing_over_a_filled_cell_needs_approval(sheets, fake):
    fill(fake)
    r = await sheets.change("r1", PLANTS, TAB, [CellChange("G5", "28", "99")])
    assert r.status == "needs_approval" and fake.writes == []
    assert "G5 is filled by a formula in another cell" in r.detail

    assert (await sheets.approve("r2", r.pending_id)).status == "applied"
    assert (await sheets.undo("r3")).status == "applied"
    assert fake.writes == [("G5", "99"), ("G5", "")]  # empty again, so the formula can fill it


async def test_approve_refuses_a_cell_that_was_filled_since(sheets, fake):
    fake.put(PLANTS, TAB, "G5", 28)
    due = fake.shown(PLANTS, TAB, "E5")
    changes = [CellChange("E5", due, "2027-01-05"), CellChange("G5", "28", "99")]
    r = await sheets.change("r1", PLANTS, TAB, changes)
    assert r.status == "needs_approval" and "G5" not in r.detail
    fill(fake)
    r = await sheets.approve("r2", r.pending_id)
    assert r.status == "conflict" and "G5" in r.detail and fake.writes == []


async def test_filled_cells_are_read_and_marked(sheets, fake):
    fill(fake)
    rows = (await sheets.read(PLANTS, TAB, "G4:G6"))["rows"]
    assert rows == [
        {"G4": {"value": "14", "formula": True}},
        {"G5": {"value": "28", "formula": "in another cell"}},
    ]


def saved(id: str, file_id: str, label: RowLabel) -> EditRecord:
    at = datetime(2026, 12, 25, tzinfo=UTC)
    edit = EditRecord(id, "r", "g", file_id, "Plants", TAB, "D4", "", "", None, "applied", at)
    return replace(edit, row=label)


@pytest.mark.parametrize("label", [RowLabel("A4", "2026-12-25"), RowLabel("C4", "kitchen")])
def test_brief_report_uses_only_a_name(label):
    """The label may be a date, or the next cell if the name itself was edited."""
    assert describe_briefly([saved("1", PLANTS, label)]) == "Saved in Plants: 1 row."


def test_brief_report_leaves_out_no_row():
    fern, cactus = RowLabel("A4", "Fern"), RowLabel("A4", "Cactus")
    moved = [saved("1", PLANTS, fern), saved("2", PLANTS, cactus)]
    assert describe_briefly(moved) == "Saved in Plants: Fern, Cactus."
    same_name = [saved("1", PLANTS, fern), saved("2", "other", cactus)]
    assert describe_briefly(same_name) == "Saved in Plants: Fern.\nSaved in Plants: Cactus."


async def test_applied_edit_has_a_brief_report_that_keeps_warnings(sheets, fake, monkeypatch):
    good = await sheets.change("r1", PLANTS, TAB, [CellChange("D4", "2026-12-18", "2026-12-25")])
    assert good.brief == "Saved in Plants: Monstera deliciosa."
    assert '"2026-12-18" -> "2026-12-25"' in good.detail

    async def unread(*_):
        return None

    monkeypatch.setattr(sheets, "_look_again", unread)
    unsure = await sheets.change("r1", PLANTS, TAB, [CellChange("D4", "2026-12-25", "2026-12-24")])
    assert unsure.brief.startswith(good.brief) and "couldn't read it back" in unsure.brief
