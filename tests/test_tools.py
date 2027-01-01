import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.config import Limits, Owner
from assistant.drive import Folder
from assistant.models import EventLink, Repeat, Schedule
from assistant.sheets import Sheets
from assistant.store import MemoryStore
from assistant.tools import (
    Input,
    Registry,
    Tool,
    ToolContext,
    ToolOutcome,
    build_registry,
)
from tests.fakes import ADA, PLANTS, WARSAW, FakeDrive, http_error, plant_sheets

TAB = "Sheet1"
NAMES = [
    "add_tab",
    "append_row",
    "ask_choice",
    "cancel_schedule",
    "change_cells",
    "change_event",
    "change_schedule",
    "create_event",
    "create_event_reminder",
    "create_reminder",
    "create_sheet_check",
    "create_sheet_file",
    "delete_event",
    "forget",
    "list_events",
    "list_files",
    "list_schedules",
    "read_event",
    "read_file",
    "read_formulas",
    "read_help",
    "read_sheet",
    "remember",
    "undo_last_change",
]
CHECK = {
    "title": "Watering",
    "label": "Water",
    "file_id": PLANTS,
    "tab": TAB,
    "header_row": 3,
    "name_col": "A",
    "due_col": "E",
    "done_col": "D",
    "repeat": {"every": "day", "at": "09:00"},
}


class Clock:
    """10:00 in Warsaw, moving on a second at each look."""

    now = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list[list[tuple[str, str]]]]] = []

    async def send(self, text: str, buttons: Any = None) -> int:
        self.sent.append((text, [[(b.label, b.data) for b in row] for row in buttons or []]))
        return len(self.sent)


class NoCreator:
    async def create_sheet(self, name: str, headers: list[str]) -> None:
        raise AssertionError("Tools must not create files")


@pytest.fixture
def fake():
    return plant_sheets()


@pytest.fixture
def drive():
    drive = FakeDrive()
    drive.add_folder("home", "Home", "root")
    drive.add(PLANTS, "Plants", "home")
    return drive


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def ctx(fake, drive, store, telegram):
    clock, limits = Clock(), Limits()
    folder = Folder(drive, "root", 15)
    return ToolContext(
        run_id="r1",
        sheets=Sheets(fake, folder, store, limits, clock),
        folder=folder,
        store=store,
        telegram=telegram,
        creator=NoCreator(),
        clock=clock,
        limits=limits,
        owner=ADA,
        request="watered them",
    )


@pytest.fixture
async def actions(store, ctx):
    """What the run is recorded to have done outside the sheets."""
    await store.claim_run("r1", "chat", ctx.clock())

    async def actions() -> list[str]:
        return (await store.get_run("r1")).actions

    return actions


@pytest.fixture
def call(ctx):
    registry = build_registry()

    async def call(name: str, /, **raw_input: Any) -> ToolOutcome:
        return await registry.call(name, raw_input, ctx)

    return call


async def ok(outcome) -> Any:
    result = await outcome
    assert not result.is_error, result.content
    return result.content


async def error(outcome) -> str:
    result = await outcome
    assert result.is_error, result.content
    return result.content


# Registry


def test_schemas_are_identical_across_builds():
    first, second = build_registry().schemas(), build_registry().schemas()
    assert json.dumps(first) == json.dumps(second)
    assert [s["name"] for s in first] == NAMES
    assert all(s["description"] and s["input_schema"]["type"] == "object" for s in first)


def test_every_input_forbids_extra_fields():
    def objects(node: Any):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for value in node.values():
                yield from objects(value)

    for schema in build_registry().schemas():
        assert all(o["additionalProperties"] is False for o in objects(schema["input_schema"]))


@pytest.mark.parametrize(
    ("name", "words"),
    [
        (
            "change_cells",
            ["decimals as your instructions say", "what the sheet now shows", "correct"],
        ),
        ("append_row", ["same rules as change_cells"]),
        ("undo_last_change", ["Added tabs are skipped", "conflict", "without asking"]),
    ],
)
def test_descriptions_explain_the_results(name, words):
    [description] = [s["description"] for s in build_registry().schemas() if s["name"] == name]
    assert [w for w in words if w not in description] == []


def test_no_tool_can_delete_or_share():
    for schema in build_registry().schemas():
        # It only asks: tests/test_event_tools.py checks that nothing is deleted before a tap.
        if schema["name"] != "delete_event":
            assert not any(w in schema["name"] for w in ("delete", "share", "permission"))


def test_access_labels():
    registry = build_registry()
    reads = [n for n in NAMES if registry.access(n) == "read"]
    assert reads == [
        "list_events",
        "list_files",
        "list_schedules",
        "read_event",
        "read_file",
        "read_formulas",
        "read_help",
        "read_sheet",
    ]
    assert registry.access("no_such_tool") == "write"


class Sample(Input):
    amount: int


def sample_registry(handler) -> Registry:
    return Registry([Tool("sample", "A sample.", Sample, "read", handler)])


@pytest.mark.parametrize(
    ("raw_input", "field"),
    [({}, "amount"), ({"amount": "many"}, "amount"), ({"amount": 1, "extra": 2}, "extra")],
)
async def test_bad_input_never_reaches_the_handler(ctx, raw_input, field):
    calls = []

    async def handler(args, ctx):
        calls.append(args)
        return ToolOutcome("done")

    outcome = await sample_registry(handler).call("sample", raw_input, ctx)
    assert outcome.is_error and field in outcome.content
    assert calls == []


async def test_nested_field_is_named(call, fake):
    changes = [{"cell": "D5", "expected": "2026-11-30"}]
    content = await error(call("change_cells", file_id=PLANTS, tab=TAB, changes=changes))
    assert "changes.0.new" in content
    assert fake.writes == []


async def test_unknown_tool(call):
    assert "no_such_tool" in await error(call("no_such_tool"))


async def test_handler_exception_is_hidden(ctx, caplog):
    async def handler(args, ctx):
        raise RuntimeError("private words")

    with caplog.at_level(logging.DEBUG):
        outcome = await sample_registry(handler).call("sample", {"amount": 1}, ctx)
    assert outcome.is_error and "private words" not in outcome.content
    assert "RuntimeError" in caplog.text and "sample" in caplog.text
    assert "private words" not in caplog.text


async def test_unexpected_failure_of_a_write_warns_against_repeating(call, store, monkeypatch):
    async def fail(*_, **__):
        raise ConnectionError

    monkeypatch.setattr(store, "set_fact", fail)
    monkeypatch.setattr(store, "schedules", fail)
    content = await error(call("remember", key="plants", value="Plants"))
    assert "may still have been saved" in content and "Don't repeat" in content
    assert "read_sheet" in content and "read_event" in content
    assert "saved" not in await error(call("list_schedules"))  # It only reads.


# Files


async def test_list_files(call):
    [file] = json.loads(await ok(call("list_files")))
    assert (file["id"], file["path"]) == (PLANTS, "Home/Plants")


async def test_read_sheet(call):
    result = json.loads(await ok(call("read_sheet", file_id=PLANTS, tab=TAB, cell_range="A5:E5")))
    [row] = result["rows"]
    assert row["A5"] == {"value": "Zamioculcas"}
    assert row["E5"]["formula"] is True


async def test_problem_with_a_file_is_explained(call):
    assert "no tab named Other" in await error(call("read_sheet", file_id=PLANTS, tab="Other"))
    assert "not in the shared folder" in await error(call("read_sheet", file_id="elsewhere"))


async def test_google_error_is_generic(call, drive):
    drive.error = http_error(500)
    assert "500" not in await error(call("list_files"))


async def test_change_cells_saves(call, fake, store, telegram):
    change = {"cell": "D5", "expected": "2026-11-30", "new": "2026-12-25"}
    content = await ok(call("change_cells", file_id=PLANTS, tab=TAB, changes=[change]))
    assert content.startswith("applied:")
    assert fake.shown(PLANTS, TAB, "D5") == "2026-12-25"
    [edit] = await store.edits_for_run("r1")
    assert edit.status == "applied"
    assert telegram.sent == []


async def test_conflict_is_an_error(call, fake):
    change = {"cell": "D5", "expected": "wrong", "new": "2026-12-25"}
    content = await error(call("change_cells", file_id=PLANTS, tab=TAB, changes=[change]))
    assert content.startswith("conflict:")
    assert fake.writes == []


async def test_failed_write_is_an_error(call, fake):
    fake.write_error = http_error(500)
    change = {"cell": "D5", "expected": "2026-11-30", "new": "2026-12-25"}
    content = await error(call("change_cells", file_id=PLANTS, tab=TAB, changes=[change]))
    assert content.startswith("failed:")


async def test_approval_shows_the_exact_change(call, ctx, fake, telegram):
    changes = [
        {"cell": "D5", "expected": "2026-11-30", "new": "2026-12-25"},
        {"cell": "E5", "expected": "2026-12-30", "new": "2027-01-05"},
    ]
    content = await ok(call("change_cells", file_id=PLANTS, tab=TAB, changes=changes))
    assert content.startswith("needs_approval:")
    assert fake.writes == []
    [(text, buttons)] = telegram.sent
    assert "Plants" in text and TAB in text
    assert 'D5: "2026-11-30" -> "2026-12-25"' in text
    old = fake.raw(PLANTS, TAB, "E5")
    assert old.startswith("=")
    assert f'E5, now showing "2026-12-30"\nOld formula: {old}\nNew value: 2027-01-05' in text
    [[(_, approve), (_, cancel)]] = buttons
    pending_id = approve.removeprefix("approve:")
    assert (approve, cancel) == (f"approve:{pending_id}", f"cancel:{pending_id}")
    assert (await ctx.sheets.approve("tap", pending_id)).status == "applied"


async def test_sent_approval_is_recorded_and_a_saved_edit_is_not(call, actions, telegram):
    for cell, old, new in [
        ("D5", "2026-11-30", "2026-12-25"),
        ("E5", "2026-12-30", "2027-01-05"),
    ]:
        changes = [{"cell": cell, "expected": old, "new": new}]
        await ok(call("change_cells", file_id=PLANTS, tab=TAB, changes=changes))
    assert await actions() == ["Sent for approval: Home/Plants, Sheet1."]


async def test_approval_that_was_not_sent_is_not_recorded(call, actions, telegram, monkeypatch):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(telegram, "send", fail)
    changes = [{"cell": "E5", "expected": "2026-12-30", "new": "2027-01-05"}]
    await error(call("change_cells", file_id=PLANTS, tab=TAB, changes=changes))
    assert await actions() == []


async def test_read_formulas(call, fake):
    cells = ["E5", "D5", "G5"]
    found = json.loads(await ok(call("read_formulas", file_id=PLANTS, tab=TAB, cells=cells)))
    assert found == {"E5": fake.raw(PLANTS, TAB, "E5"), "D5": None, "G5": None}
    assert "outside" in await error(
        call("read_formulas", file_id=PLANTS, tab=TAB, cells=["E99999"])
    )


async def test_approval_shows_the_old_and_the_new_formula(call, fake, telegram):
    old = fake.raw(PLANTS, TAB, "E5")
    changes = [{"cell": "E5", "expected": "2026-12-30", "new": "=D5+10"}]
    await ok(call("change_cells", file_id=PLANTS, tab=TAB, changes=changes))
    [(text, _)] = telegram.sent
    assert f"Old formula: {old}\nNew formula: =D5+10" in text


async def test_approval_warns_that_a_formula_in_another_cell_would_stop(call, fake, telegram):
    fake.put(PLANTS, TAB, "G4", "=ARRAYFORMULA(C4:C5*2)", 14)
    fake.put(PLANTS, TAB, "G5", "", 28)
    changes = [{"cell": "G5", "expected": "28", "new": "99"}]
    await ok(call("change_cells", file_id=PLANTS, tab=TAB, changes=changes))
    [(text, _)] = telegram.sent
    assert 'G5: "28" -> "99"' in text
    assert "G5 is filled by a formula in another cell, which would stop working" in text


async def test_new_row_with_a_formula_needs_approval(call, fake, telegram):
    fake.add_tab(PLANTS, "Treningi")
    values = ["2026-12-25", "", "=20+20"]
    content = await ok(call("append_row", file_id=PLANTS, tab="Treningi", values=values))
    assert content.startswith("needs_approval:")
    [(text, [[(_, approve), _]])] = telegram.sent
    assert "Treningi" in text and '"2026-12-25"' in text and '"=20+20"' in text
    assert "C1" in text
    assert approve.startswith("approve:")
    assert fake.writes == []


async def test_add_tab_append_and_undo(call, fake):
    headers = ["data", "typ", "minuty", "notatki"]
    await ok(call("add_tab", file_id=PLANTS, title="Treningi", headers=headers))
    values = ["2026-12-25", "nogi", "40", ""]
    await ok(call("append_row", file_id=PLANTS, tab="Treningi", values=values))
    assert fake.shown(PLANTS, "Treningi", "B2") == "nogi"
    await ok(call("undo_last_change"))
    assert fake.shown(PLANTS, "Treningi", "B2") == ""


async def test_undo_conflict_gives_the_id_to_skip(call, fake):
    for cell in ("D4", "D5"):
        change = {"cell": cell, "expected": fake.shown(PLANTS, "Sheet1", cell), "new": "2026-12-25"}
        await ok(call("change_cells", file_id=PLANTS, tab="Sheet1", changes=[change]))
    before = fake.shown(PLANTS, "Sheet1", "D4")
    fake.put(PLANTS, "Sheet1", "D5", "2026-01-01")
    refused = await call("undo_last_change")
    assert refused.is_error
    await ok(call("undo_last_change", skip=refused.content.rpartition("Change ID: ")[2]))
    assert fake.shown(PLANTS, "Sheet1", "D4") != before
    assert fake.shown(PLANTS, "Sheet1", "D5") == "2026-01-01"


async def test_create_sheet_file_only_asks(call, ctx, drive, store, telegram):
    before = len(drive.items)
    await ok(call("create_sheet_file", name="Books", headers=["title", "author"]))
    assert len(drive.items) == before
    [(text, [[(create_label, create), (change_label, change)]])] = telegram.sent
    assert "Books" in text and "title, author" in text
    assert (create_label, change_label) == ("Create", "Change")
    request_id = create.removeprefix("create:")
    assert (create, change) == (f"create:{request_id}", f"change:{request_id}")
    request = await store.claim_file_request(request_id, "approved", ctx.clock())
    assert (request.name, request.headers) == ("Books", ["title", "author"])
    assert timedelta(hours=23) < request.expires_at - ctx.clock() < timedelta(hours=24)


# Questions and facts


async def test_ask_choice(call, ctx, store, telegram):
    options = ["All", "Only those due", "Choose"]
    outcome = await call("ask_choice", question="Which plants?", options=options)
    assert outcome.ends_turn and not outcome.is_error
    [(text, buttons)] = telegram.sent
    assert text == "Which plants?"
    assert [label for [(label, _)] in buttons] == options
    prompt_id = buttons[0][0][1].split(":")[1]
    assert [data for [(_, data)] in buttons] == [f"choice:{prompt_id}:{n}" for n in range(3)]
    prompt = await store.get_prompt(prompt_id)
    assert prompt.options == options
    assert (prompt.question, prompt.request) == ("Which plants?", "watered them")
    assert timedelta(hours=23) < prompt.expires_at - ctx.clock() < timedelta(hours=24)


@pytest.mark.parametrize("options", [["One"], [str(n) for n in range(9)], ["One", " "]])
async def test_ask_choice_needs_2_to_8_options(call, telegram, options):
    outcome = await call("ask_choice", question="Which?", options=options)
    assert outcome.is_error and "options" in outcome.content and not outcome.ends_turn
    assert telegram.sent == []


async def test_remember_and_forget(call, store):
    await ok(call("remember", key="plants", value="Home/Plants"))
    assert await store.facts() == {"plants": "Home/Plants"}
    assert "plants" in await error(call("forget", key="plant"))
    await ok(call("forget", key="plants"))
    assert await store.facts() == {}


async def test_questions_proposals_and_facts_are_recorded(call, actions):
    await ok(call("remember", key="plants", value="Home/Plants"))
    await ok(call("forget", key="plants"))
    await error(call("forget", key="plants"))
    await ok(call("create_sheet_file", name="Books", headers=["title"]))
    await ok(call("ask_choice", question="Which plants?", options=["All", "Choose"]))
    assert await actions() == [
        "Saved the fact plants.",
        "Removed the fact plants.",
        "Proposed a new sheet: Books.",
        "Asked: Which plants?",
    ]


# Schedules


async def test_schedule_changes_are_recorded(call, actions, store):
    await ok(call("create_reminder", title="Dentist", text="Call", next_at="2026-12-26T15:00"))
    [schedule] = await store.schedules()
    await ok(call("change_schedule", id=schedule.id, next_at="2026-12-27T15:00"))
    await ok(call("cancel_schedule", id=schedule.id))
    await error(call("cancel_schedule", id=schedule.id))
    await ok(call("create_sheet_check", **CHECK))
    assert await actions() == [
        "Saved the reminder Dentist, next at 2026-12-26 15:00.",
        "Changed the reminder Dentist, next at 2026-12-27 15:00.",
        "Cancelled Dentist.",
        "Saved the sheet check Watering, next at 2026-12-26 09:00.",
    ]


async def test_failure_to_record_does_not_fail_the_tool(call, store, monkeypatch):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(store, "record_action", fail)
    await ok(call("create_reminder", title="Pill", text="Pill", next_at="2026-12-26T15:00"))
    assert len(await store.schedules()) == 1


async def test_change_keeps_a_move_made_meanwhile(call, store, monkeypatch):
    """/tick moves the schedule after the tool has read it."""
    repeat = {"every": "day", "at": "11:00"}
    await ok(call("create_reminder", title="Pill", text="Pill", repeat=repeat))
    [before] = await store.schedules()
    moved = before.next_at + timedelta(days=1)

    async def read_then_move() -> list:
        await store.move_schedule(before.id, before.next_at, moved)
        return [before]

    with monkeypatch.context() as patch:
        patch.setattr(store, "schedules", read_then_move)
        await ok(call("change_schedule", id=before.id, title="Pills"))
    [after] = await store.schedules()
    assert (after.title, after.next_at) == ("Pills", moved)


@pytest.mark.parametrize(
    ("name", "fields"), [("change_schedule", {"title": "X"}), ("cancel_schedule", {})]
)
async def test_schedule_that_ended_meanwhile(call, actions, store, monkeypatch, name, fields):
    await ok(call("create_reminder", title="Pill", text="Pill", next_at="2026-12-26T15:00"))
    [before] = await store.schedules()
    await store.delete_schedule(before.id)

    async def outdated() -> list:
        return [before]

    monkeypatch.setattr(store, "schedules", outdated)
    assert "no schedule" in await error(call(name, id=before.id, **fields))
    assert len(await actions()) == 1


async def test_one_off_reminder(call, store):
    content = await ok(
        call("create_reminder", title="Dentist", text="Call", next_at="2026-12-26T15:00")
    )
    assert "2026-12-26 15:00" in content
    [schedule] = await store.schedules()
    assert (schedule.kind, schedule.title, schedule.text) == ("reminder", "Dentist", "Call")
    assert schedule.next_at == datetime(2026, 12, 26, 15, 0, tzinfo=WARSAW)
    assert schedule.repeat is None


async def test_reminder_uses_the_owners_zone(ctx, store):
    owner = Owner("Ada", ZoneInfo("America/New_York"))
    registry, ctx = build_registry(), replace(ctx, owner=owner)
    asked = {"title": "Dentist", "text": "Call"}
    # It is 04:00 in New York, and 10:00 in Warsaw.
    outcome = await registry.call("create_reminder", asked | {"next_at": "2026-12-25T09:00"}, ctx)
    assert not outcome.is_error and "2026-12-25 09:00" in outcome.content
    [schedule] = await store.schedules()
    assert schedule.next_at == datetime(2026, 12, 25, 14, 0, tzinfo=UTC)
    outcome = await registry.call("create_reminder", asked | {"next_at": "2026-12-25T03:00"}, ctx)
    assert "It is now 2026-12-25 04:00, America/New_York time." in outcome.content


async def test_weekly_reminder(call, store):
    repeat = {"every": "week", "at": "18:30", "weekdays": ["monday", "thursday"]}
    content = await ok(call("create_reminder", title="Bins", text="Bins out", repeat=repeat))
    assert "2026-12-28 18:30" in content  # 25 December 2026 is a Friday
    [schedule] = await store.schedules()
    assert schedule.repeat == Repeat("week", time(18, 30), weekdays=[0, 3])


async def test_repeating_reminder_with_a_first_run(call, store):
    repeat = {"every": "day", "at": "09:00"}
    next_at = "2027-01-10T09:00"
    await ok(call("create_reminder", title="Pill", text="Pill", repeat=repeat, next_at=next_at))
    [schedule] = await store.schedules()
    assert schedule.next_at == datetime(2027, 1, 10, 9, 0, tzinfo=WARSAW)
    assert schedule.repeat == Repeat("day", time(9, 0))


@pytest.mark.parametrize(
    ("fields", "words"),
    [
        ({"next_at": "2026-12-25T09:59"}, "past"),
        ({"next_at": "2026-02-30T09:00"}, "next_at"),
        ({"next_at": "2026-12-26T15:00Z"}, "next_at"),
        ({}, "next_at"),
        ({"repeat": {"every": "week", "at": "09:00"}}, "weekdays"),
        ({"repeat": {"every": "month", "at": "09:00"}}, "day"),
        ({"repeat": {"every": "day", "at": "09:00", "weekdays": ["monday"]}}, "weekdays"),
        ({"repeat": {"every": "day", "at": "25:00"}}, "repeat.at"),
    ],
)
async def test_bad_times_are_refused(call, store, fields, words):
    content = await error(call("create_reminder", title="T", text="T", **fields))
    assert words in content
    assert await store.schedules() == []


async def test_sheet_check(call, store):
    content = await ok(call("create_sheet_check", **CHECK))
    assert "2026-12-26 09:00" in content
    [schedule] = await store.schedules()
    assert schedule.kind == "sheet_check" and schedule.title == "Watering"
    check = schedule.check
    assert (check.file_id, check.tab, check.header_row) == (PLANTS, TAB, 3)
    assert (check.name_col, check.due_col, check.done_col) == ("A", "E", "D")
    assert check.label == "Water"


@pytest.mark.parametrize(
    ("fields", "words"),
    [
        ({"tab": "Other"}, "no tab named Other"),
        ({"file_id": "elsewhere"}, "shared folder"),
        ({"due_col": "B"}, "no dates"),
        ({"done_col": "E"}, "formula"),
        ({"due_col": "5"}, "due_col"),
    ],
)
async def test_sheet_check_that_could_not_work_is_refused(call, store, fields, words):
    assert words in await error(call("create_sheet_check", **CHECK | fields))
    assert await store.schedules() == []


async def test_list_schedules(call):
    assert json.loads(await ok(call("list_schedules"))) == []
    await ok(call("create_sheet_check", **CHECK))
    await ok(call("create_reminder", title="Dentist", text="Call", next_at="2026-12-25T15:00"))
    reminder, check = json.loads(await ok(call("list_schedules")))
    assert (reminder["title"], reminder["text"]) == ("Dentist", "Call")
    assert reminder["next_at"] == "2026-12-25 15:00"
    assert "repeat" not in reminder
    assert check["repeat"] == {"every": "day", "at": "09:00"}
    assert check["check"]["due_col"] == "E"


async def test_change_schedule(call, store):
    repeat = {"every": "week", "at": "18:30", "weekdays": ["monday"]}
    await ok(call("create_reminder", title="Bins", text="Bins out", repeat=repeat))
    [before] = await store.schedules()
    content = await ok(call("change_schedule", id=before.id, next_at="2026-12-29T18:30"))
    assert "2026-12-29 18:30" in content
    [moved] = await store.schedules()
    assert moved.repeat == before.repeat and moved.text == "Bins out"

    monthly = {"every": "month", "at": "08:00", "day": 1}
    await ok(call("change_schedule", id=before.id, repeat=monthly, text="Rent"))
    [changed] = await store.schedules()
    assert changed.next_at == datetime(2027, 1, 1, 8, 0, tzinfo=WARSAW)
    assert (changed.repeat, changed.text) == (Repeat("month", time(8, 0), day=1), "Rent")
    assert changed.id == before.id


async def test_change_schedule_refusals(call, store):
    await ok(call("create_sheet_check", **CHECK))
    [before] = await store.schedules()
    assert "no schedule" in await error(call("change_schedule", id="nope", title="X"))
    assert "Nothing to change" in await error(call("change_schedule", id=before.id))
    assert "Nothing to change" in await error(call("change_schedule", id=before.id, title=None))
    assert "past" in await error(call("change_schedule", id=before.id, next_at="2026-12-24T09:00"))
    assert "reminder" in await error(call("change_schedule", id=before.id, text="Hello"))
    assert await store.schedules() == [before]


async def test_event_reminder_is_not_changed_as_another_kind(call, store, actions):
    link = EventLink("c1", "e1", minutes_before=30)
    next_at = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    before = Schedule("s1", "Dentist", "event_reminder", next_at, event=link)
    await store.save_schedule(before)
    for change in ({"next_at": "2026-12-26T15:00"}, {"repeat": {"every": "day", "at": "08:00"}}):
        assert "event" in await error(call("change_schedule", id="s1", **change))
    assert "text" in await error(call("change_schedule", id="s1", text="Hello"))
    assert await store.schedules() == [before]
    await ok(call("change_schedule", id="s1", title="Teeth"))
    [action] = await actions()
    assert "the event reminder Teeth" in action
    [changed] = await store.schedules()
    assert changed == replace(before, title="Teeth")


async def test_cancel_schedule(call, store):
    await ok(call("create_reminder", title="Dentist", text="Call", next_at="2026-12-26T15:00"))
    [schedule] = await store.schedules()
    assert "no schedule" in await error(call("cancel_schedule", id="nope"))
    await ok(call("cancel_schedule", id=schedule.id))
    assert await store.schedules() == []
