"""The whole service with fakes: Telegram, Google, Cloud Tasks and a scripted Claude."""

import importlib
import json
import logging
import re
import sys
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path

import google.auth
import httpx
import pytest
from anthropic import APITimeoutError
from google.auth.credentials import AnonymousCredentials
from scripts.check_phrases import show_to_read, try_all, try_phrase

from assistant.app import create_app
from assistant.calendars import Calendars
from assistant.config import Limits, Settings
from assistant.drive import Folder
from assistant.event_links import Followers
from assistant.events import from_google, version
from assistant.logs import JsonFormatter, describe_error
from assistant.prompt import system_prompt
from assistant.queue import Queue
from assistant.reader import Reader
from assistant.runner import ClaudeAgent, Runner
from assistant.schedules import Schedules
from assistant.sheets import Sheets
from assistant.store import MemoryStore
from assistant.tools import ToolContext, build_registry
from tests.fakes import (
    ADA,
    PLANTS,
    FakeCalendar,
    FakeDrive,
    FakeTelegram,
    http_error,
    make_pdf,
    plant_sheets,
)
from tests.test_agent import REQUEST, FakeClient, call, reply, text

ENV = {
    "OWNER_ID": "42",
    "FOLDER_ID": "root",
    "PROJECT_ID": "project",
    "REGION": "europe-central2",
    "QUEUE": "runs",
    "SERVICE_URL": "https://bot.example",
    "INVOKER_EMAIL": "invoker@example.iam.gserviceaccount.com",
    "TELEGRAM_TOKEN": "token",
    "WEBHOOK_SECRET": "hook-secret",
    "ANTHROPIC_API_KEY": "key",
    "OWNER_NAME": "Ada",
    "TIME_ZONE": "Europe/Warsaw",
}
GOOGLE = {"Authorization": "Bearer google"}
TAB = "Sheet1"
CHECK = {
    "title": "Plant check",
    "label": "Needs water",
    "file_id": PLANTS,
    "tab": TAB,
    "header_row": 3,
    "name_col": "A",
    "due_col": "E",
    "done_col": "D",
    "repeat": {"every": "day", "at": "09:00"},
}


class Clock:
    now = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=1)  # So that later edits are later.
        return self.now


class FakeTasks:
    def __init__(self) -> None:
        self.waiting: list = []

    async def create_task(self, *, parent, task, timeout) -> None:
        self.waiting.append(task.http_request)


class Bot:
    def __init__(self, *replies: dict | Exception) -> None:
        settings = Settings.from_env(ENV)
        self.clock, limits, zone = Clock(), Limits(), settings.owner.time_zone
        self.claude, self.tasks = FakeClient(*replies), FakeTasks()
        self.telegram, self.store, self.fake = FakeTelegram(), MemoryStore(), plant_sheets()
        drive = FakeDrive()
        drive.add(PLANTS, "Plants", "root")
        folder = Folder(drive, "root", 15)
        sheets = Sheets(self.fake, folder, self.store, limits, self.clock)

        self.google = FakeCalendar()
        calendars = Calendars(
            self.google, ["c1"], "bot@example.com", 15, zone, limits,
            follow=Followers(self.store, zone, self.clock),
        )  # fmt: skip
        reader = Reader(drive, folder, self.telegram, self.claude, limits)

        def context(run_id: str) -> ToolContext:
            return ToolContext(
                run_id, sheets, folder, self.store, self.telegram, None, self.clock, limits,
                reader=reader, owner=settings.owner, calendars=calendars,
            )  # fmt: skip

        agent = ClaudeAgent(
            self.claude, build_registry(), context, limits, system_prompt(settings.owner)
        )
        app = create_app(
            settings,
            self.telegram,
            Queue(self.tasks, settings),
            Runner(self.store, self.telegram, agent, sheets, limits, self.clock, zone=zone),
            self.store,
            sheets,
            lambda token, audience: {"email": settings.invoker_email, "email_verified": True},
            schedules=Schedules(
                self.store,
                sheets,
                self.telegram,
                self.clock,
                limits,
                zone=zone,
                calendars=calendars,
            ),  # fmt: skip
            creator=None,
            calendars=calendars,
            clock=self.clock,
        )
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url=settings.service_url
        )
        self.updates = count(1)

    async def _telegram(self, **update) -> None:
        headers = {"X-Telegram-Bot-Api-Secret-Token": "hook-secret"}
        body = {"update_id": next(self.updates)} | update
        assert (await self.http.post("/telegram", json=body, headers=headers)).status_code == 200
        # Cloud Tasks then makes the calls that were queued.
        while self.tasks.waiting:
            task = self.tasks.waiting.pop(0)
            answer = await self.http.post(task.url, content=task.body, headers=GOOGLE)
            assert answer.status_code == 200

    async def say(self, words: str) -> None:
        chat = {"id": 42, "type": "private"}
        date = int(self.clock.now.timestamp())
        message = {"message_id": 1, "date": date, "from": {"id": 42}, "chat": chat, "text": words}
        await self._telegram(message=message)

    async def send_pdf(self, id: str, content: bytes) -> None:
        self.telegram.files[id] = content
        date = int(self.clock.now.timestamp())
        document = {"file_id": id, "file_name": "bill.pdf", "mime_type": "application/pdf"}
        chat = {"id": 42, "type": "private"}
        message = {"message_id": 1, "date": date, "from": {"id": 42}, "chat": chat}
        await self._telegram(message=message | {"document": document})

    async def tap(self, label: str) -> None:
        message = {"message_id": 2, "date": 0, "chat": {"id": 42, "type": "private"}}
        data = self.telegram.button(label)
        query = {"id": "tap", "from": {"id": 42}, "data": data, "message": message}
        await self._telegram(callback_query=query)

    async def tick(self) -> None:
        assert (await self.http.post("/tick", headers=GOOGLE)).status_code == 200

    def shown(self, cell: str) -> str:
        return self.fake.shown(PLANTS, TAB, cell)


def water(id: str, cell: str, old: str, new: str = "2026-12-25") -> dict:
    changes = [{"cell": cell, "expected": old, "new": new}]
    return call(id, "change_cells", file_id=PLANTS, tab=TAB, changes=changes)


async def test_message_to_edit_to_undo():
    bot = Bot(
        reply(call("1", "list_files")),
        reply(call("2", file_id=PLANTS)),
        reply(water("3", "D10", "2026-12-22")),
        reply(text("Saved: Calathea.")),
        reply(call("4", "undo_last_change")),
        reply(text("Undone.")),
    )
    await bot.say("watered the calathea")
    assert bot.shown("D10") == "2026-12-25"
    assert bot.telegram.texts == ["Saved: Calathea."]

    await bot.say("undo")
    assert bot.shown("D10") == "2026-12-22"
    assert bot.telegram.texts[-1] == "Undone."

    # The second message continues the first one's conversation, and Claude saw real results.
    history = bot.claude.requests[-1]["messages"]
    assert bot.claude.requests[4]["messages"][:7] == history[:7]
    results = [b for m in history for b in m["content"] if isinstance(b, dict) and "is_error" in b]
    assert [r["is_error"] for r in results] == [False] * 4
    assert "Calathea" in results[1]["content"]
    assert results[2]["content"].startswith("applied: Saved in Plants")
    assert results[3]["content"].startswith("applied: Restored in Plants")


async def test_question_then_choice():
    options = ["All", "Only those due", "Choose"]
    bot = Bot(
        reply(call("1", "ask_choice", question="Which ones?", options=options)),
        reply(text("Type the names.")),
    )
    await bot.say("watered the plants")
    assert bot.telegram.texts == ["Which ones?"]
    await bot.tap("Choose")
    assert bot.telegram.texts[-1] == "Type the names."
    # The answer follows the tool results, both from the user.
    last = bot.claude.requests[-1]["messages"]
    assert [m["role"] for m in last] == ["user", "assistant", "user", "user"]
    assert last[-1]["content"].endswith("Choose")
    assert bot.fake.writes == []


async def test_approval_reaches_claude_with_the_next_message():
    bot = Bot(
        reply(water("1", "E5", "2026-12-30", "2027-01-05")),
        reply(text("Waiting for you.")),
        reply(text("Yes.")),
    )
    await bot.say("next watering of the zamioculcas is 5 January")
    assert bot.fake.writes == []
    await bot.tap("Approve")
    assert bot.shown("E5") == "2027-01-05"
    await bot.say("is it saved?")
    assert "They tapped Approve" in bot.claude.requests[-1]["messages"][-1]["content"]


async def test_plant_check_and_done():
    bot = Bot(reply(call("1", "create_sheet_check", **CHECK)), reply(text("From tomorrow.")))
    await bot.say("every day at 9 tell me which plants need water")
    await bot.tick()
    assert bot.telegram.texts == ["From tomorrow."]

    bot.clock.now = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    await bot.tick()
    await bot.tick()
    assert len(bot.telegram.texts) == 2
    due = [f"D{row}" for row in range(4, 13) if bot.shown(f"E{row}") <= "2026-12-26"]
    assert "Monstera deliciosa" in bot.telegram.texts[1] and "D4" in due

    bot.clock.now = datetime(2026, 12, 26, 23, 10, tzinfo=UTC)  # 00:10 on the 27th in Warsaw
    await bot.tap("Done")
    await bot.tap("Done")
    assert bot.fake.writes == [(cell, "2026-12-27") for cell in due]
    assert "Recorded 2026-12-27" in bot.telegram.texts[2] and len(bot.telegram.texts) == 3


async def test_edit_before_a_question_is_reported():
    options = ["Aureum", "Pinnatum"]
    bot = Bot(
        reply(water("1", "D10", "2026-12-22")),
        reply(call("2", "ask_choice", question="Which epipremnum?", options=options)),
    )
    await bot.say("watered the calathea and the epipremnum")
    assert bot.shown("D10") == "2026-12-25"
    assert bot.telegram.texts == ["Which epipremnum?", "Saved in Plants: Calathea."]


async def test_reminder_saved_before_a_failure_is_named():
    pills = {"title": "Pills", "text": "Take pills", "repeat": {"every": "day", "at": "09:30"}}
    bot = Bot(
        reply(call("1", "create_reminder", **pills)),
        APITimeoutError(REQUEST),
        reply(text("It is set already.")),
    )
    await bot.say("remind me daily at 9:30 to take pills")
    [message] = bot.telegram.texts
    assert "Saved the reminder Pills" in message and "No files were changed" not in message
    # Claude knows it too, so asking again doesn't have to make a second one.
    await bot.say("remind me daily at 9:30 to take pills")
    assert "Saved the reminder Pills" in bot.claude.requests[-1]["messages"][-1]["content"]


async def test_undo_after_two_rows_were_swapped_writes_nothing():
    changes = [
        {"cell": "D4", "expected": "2026-12-18", "new": "2026-12-25"},
        {"cell": "D5", "expected": "2026-11-30", "new": "2026-12-25"},
    ]
    bot = Bot(
        reply(call("1", "change_cells", file_id=PLANTS, tab=TAB, changes=changes)),
        reply(text("Saved: Monstera, Zamioculcas.")),
        reply(call("2", "undo_last_change")),
        reply(text("The rows have moved, so I undid nothing.")),
    )
    await bot.say("watered the monstera and the zamioculcas")
    cells = bot.fake.files[PLANTS][TAB].cells
    for column in range(1, 9):
        above, below = cells.pop((4, column), None), cells.pop((5, column), None)
        cells.update({(r, column): c for r, c in ((4, below), (5, above)) if c})
    bot.fake.writes.clear()

    await bot.say("undo")
    assert bot.fake.writes == []
    assert [bot.shown(c) for c in ("A4", "D4", "D5")] == ["Zamioculcas"] + ["2026-12-25"] * 2
    [result] = bot.claude.requests[-1]["messages"][-1]["content"]
    assert result["is_error"] and result["content"].startswith("conflict: The rows seem to have")


async def test_finished_buttons_are_not_reported_later():
    bot = Bot(
        reply(water("1", "E5", "2026-12-30", "2027-01-05")),
        reply(call("2", "ask_choice", question="Which ones?", options=["All", "Choose"])),
        reply(text("Type the names.")),
    )
    await bot.say("move the zamioculcas, and I watered the plants")
    await bot.tap("Approve")
    await bot.tap("Choose")
    before = len(bot.telegram.texts)
    bot.clock.now += timedelta(minutes=10)
    await bot.tick()
    assert len(bot.telegram.texts) == before


# The phrase check, without real Claude


async def test_phrase_check_accepts_the_right_edit():
    client = FakeClient(
        reply(water("1", "D8", "2026-12-19")), reply(text("Watered the philodendron."))
    )
    phrase = {"messages": ["watered the philodendron"], "cells": {"D8": "2026-12-25"}}
    result = await try_phrase(client, ADA, phrase)
    assert result.problems == [] and len(result.seconds) == 1


async def test_phrase_check_finds_what_is_wrong(capsys):
    phrases = json.loads(Path(__file__).with_name("phrases.json").read_text())
    assert len(phrases) == 45
    # Claude that only ever talks: no phrase may pass, unless a person has to read the answer.
    results = []
    client = FakeClient(*(reply(text("Saved.")) for _ in range(60)))
    assert not await try_all(client, ADA, phrases, results.append)
    assert len(results) == 45
    assert [r.messages for r in results if not r.problems and not r.to_read] == []
    to_read = [r for r in results if r.to_read]
    assert sorted(" / ".join(r.messages) for r in to_read) == [
        "add lunch with Ola to my calendar for tomorrow",
        "remind me about the dentist",
        "remind me of today's stand-up the day before at 18:00",
        "watered the calathea / move the dentist to 16:00 / undo that",
    ]
    for result in to_read:
        show_to_read([result])
        assert "bot: Saved." in capsys.readouterr().out

    client = FakeClient(reply(water("1", "D8", "2026-12-19")), reply(text("Saved.")))
    result = await try_phrase(client, ADA, {"messages": ["watered the calathea"], "cells": {}})
    assert any("changed cells" in p and "D8" in p for p in result.problems)


async def test_phrase_check_reads_workouts():
    headers = ["data", "typ", "minuty", "notatki"]
    client = FakeClient(
        reply(call("1", "add_tab", file_id=PLANTS, title="Treningi", headers=headers)),
        reply(
            call(
                "2",
                "append_row",
                file_id=PLANTS,
                tab="Treningi",
                values=["2026-12-25", "legs", "40"],
            )
        ),
        reply(text("Saved.")),
    )
    workouts = [{"data": "2026-12-25", "minuty": "40"}]
    result = await try_phrase(client, ADA, {"messages": ["workout"], "workouts": workouts})
    assert result.problems == []


# Start-up


async def test_main_builds_the_service_from_the_environment(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(google.auth, "default", lambda **_: (AnonymousCredentials(), "project"))
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        app = importlib.import_module("assistant.main").build(ENV)
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        sys.modules.pop("assistant.main", None)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://bot.example")
    assert (await http.get("/health")).status_code == 200
    assert (await http.post("/tick")).status_code == 403


def test_app_needs_no_environment(monkeypatch):
    for key in ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delitem(sys.modules, "assistant.app")
    importlib.import_module("assistant.app")


def test_logs_are_json_without_the_text_of_errors():
    try:
        raise ValueError("unlogged words")
    except ValueError:
        record = logging.getLogger("x").makeRecord(
            "x", logging.ERROR, __file__, 1, "Failed: %s", ("tg-1",), sys.exc_info()
        )
    line = JsonFormatter().format(record)
    entry = json.loads(line)
    assert (entry["severity"], entry["message"], entry["error"]) == (
        "ERROR",
        "Failed: tg-1",
        "ValueError",
    )
    assert "test_end_to_end.py" in entry["trace"][0]
    assert re.fullmatch(
        r"Failed: …: ValueError at test_end_to_end\.py:\d+ in test_logs_\w+", entry["summary"]
    )
    assert "unlogged" not in line


def summary(message: str) -> str:
    record = logging.getLogger("x").makeRecord("x", logging.ERROR, "", 1, message, (), None)
    return json.loads(JsonFormatter().format(record))["summary"]


def test_summary_is_the_same_for_the_same_problem():
    """Each new summary is an email of its own, and Google sends at most 20 a day."""
    assert summary("Run tg-12 failed: KeyError at a.py:5 in f") == (
        "Run … failed: KeyError at a.py:5 in f"
    )
    assert summary(f"Schedule snooze-{'0a' * 16} failed") == "Schedule snooze-… failed"
    assert summary("Run tg-1 hit the limit: trigger=chat elapsed=181 step=read_sheet") == (
        "Run … hit the limit: trigger=chat elapsed=… step=read_sheet"
    )


def test_summary_leaves_out_what_a_library_adds_below_the_first_line():
    """asyncio adds the error itself there, which can hold the address of a file."""
    assert summary("Task exception was never retrieved\nfuture: <private>") == (
        "Task exception was never retrieved"
    )
    assert summary("") == ""


def test_error_that_was_never_raised_has_no_place():
    assert describe_error(TimeoutError("private")) == "TimeoutError"


def about_event(call_id: str, name: str, **fields) -> dict:
    return call(call_id, name) | {"input": {"calendar": 1, "id": "e"} | fields}


async def test_a_deletion_waits_for_a_tap():
    bot = Bot(
        reply(call("1", "list_events", first_day="2027-01-04", last_day="2027-01-04")),
        reply(about_event("2", "read_event")),
    )
    item = bot.google.add("c1", "e", "2027-01-04", "2027-01-05", summary="Review")
    seen = version(from_google("c1", item), None)
    bot.claude.replies += [
        reply(about_event("3", "delete_event", version=seen)),
        reply(text("Tap Delete to remove it.")),
    ]
    await bot.say("delete the review on Monday")
    assert bot.google.writes == [] and len(bot.telegram.texts) == 2
    await bot.tap("Delete")
    assert bot.google.writes == [("delete", "none")]
    assert bot.telegram.texts[-1] == "Deleted Review, 2027-01-04, all day."


def result(bot: Bot, request: int = -1) -> str:
    """The result of a tool, as Claude saw it."""
    [block] = bot.claude.requests[request]["messages"][-1]["content"]
    assert not block["is_error"], block["content"]
    return block["content"]


async def test_a_question_about_the_day():
    bot = Bot(
        reply(call("1", "list_events", first_day="2026-12-25", last_day="2026-12-25")),
        reply(text("Today:\n14:00-15:00 Dentist, 12 High Street")),
    )
    at = "2026-12-25T{}:00+01:00"
    place = {"location": "12 High Street"}
    bot.google.add("c1", "d", at.format("14:00"), at.format("15:00"), summary="Dentist", **place)
    bot.google.add("c1", "later", "2026-12-26", "2026-12-27", summary="Fair")
    await bot.say("what's my schedule for today?")
    [event] = json.loads(result(bot))["events"]
    assert (event["title"], event["when"]) == ("Dentist", "2026-12-25 14:00-15:00")
    assert event["place"] == "12 High Street"
    assert bot.telegram.texts == ["Today:\n14:00-15:00 Dentist, 12 High Street"]
    assert bot.google.writes == []


async def test_a_new_event():
    new = {"title": "Dentist", "start": "2026-12-28T14:00", "place": "12 High Street"}
    bot = Bot(
        reply(call("1", "create_event", **new)),
        reply(text("Added the dentist on Monday at 14:00.")),
    )
    await bot.say("add the dentist on Monday at 14, 12 High Street")
    assert result(bot).startswith("Saved.")
    [event] = bot.google.events_by_id.values()
    assert (event["summary"], event["location"]) == ("Dentist", "12 High Street")
    assert event["start"]["dateTime"] == "2026-12-28T14:00:00+01:00"
    assert event["end"]["dateTime"] == "2026-12-28T15:00:00+01:00"
    assert bot.google.writes == [("insert", "none")]
    assert bot.telegram.texts == ["Added the dentist on Monday at 14:00."]


class Died(BaseException):
    """The process ends here, so nothing after this runs."""


def die() -> None:
    raise Died


async def stuck_report(bot: Bot, words: str) -> str:
    """What the owner reads after a request during which the process dies."""
    with pytest.raises(Died):
        await bot.say(words)
    before = len(bot.telegram.texts)
    bot.clock.now += timedelta(minutes=10)
    await bot.tick()
    await bot.tick()
    [said] = bot.telegram.texts[before:]
    return said


NEW_EVENT = {"title": "Dentist", "start": "2026-12-28T14:00"}


async def test_an_event_saved_just_before_the_process_died_is_not_denied():
    bot = Bot(reply(call("1", "create_event", **NEW_EVENT)))
    bot.google.after["insert"] = [die]
    said = await stuck_report(bot, "add the dentist on Monday at 14")
    assert len(bot.google.events_by_id) == 1
    assert "The new event Dentist may have been saved. Please check the calendar." in said
    assert "No files were changed" not in said


async def test_what_was_done_before_such_an_event_is_named_too():
    bot = Bot(
        reply(
            water("1", "D10", "2026-12-22"),
            call("2", "create_event", title="Lunch", start="2026-12-28T12:00"),
            call("3", "create_event", **NEW_EVENT),
        )
    )
    bot.google.after["insert"] = [lambda: None, die]
    said = await stuck_report(bot, "watered the calathea, and add lunch and the dentist")
    assert "Saved: Plants, Sheet1: D10" in said
    assert "Created the event Lunch" in said
    assert "The new event Dentist may have been saved. Please check the calendar." in said
    assert "Lunch may have" not in said


async def series_change(start: str, scope: str, **fields) -> Bot:
    """About to change a weekly series, as far as the process lives."""
    bot = Bot()
    times = ("2026-12-28T14:00:00+01:00", "2026-12-28T15:00:00+01:00")
    bot.google.add("c1", "s", *times, recurrence=["RRULE:FREQ=WEEKLY;COUNT=4"], summary="Yoga")
    series = bot.google.events_by_id["s"]
    event = bot.google._find(start)
    seen = version(*(from_google("c1", each) for each in (event, series)))
    given = {"calendar": 1, "id": start, "version": seen, "scope": scope} | fields
    bot.claude.replies = [reply(call("1", "change_event") | {"input": given})]
    return bot


@pytest.mark.parametrize("scope", ["this", "all"])
async def test_a_change_saved_just_before_the_process_died_is_not_denied(scope):
    bot = await series_change("s_20270104T130000Z", scope, title="Course")
    bot.google.after["patch"] = [die]
    said = await stuck_report(bot, "rename yoga")
    assert "The change to the event Yoga may have been saved. Please check the calendar." in said
    assert "No files were changed" not in said


@pytest.mark.parametrize("step", ["insert", "patch"])
async def test_a_split_during_which_the_process_died_says_that_both_series_may_exist(step):
    bot = await series_change("s_20270104T130000Z", "following", title="Course")
    bot.google.after[step] = [die]
    said = await stuck_report(bot, "rename yoga from 4 January on")
    assert "may have been saved" in said and "Please check the calendar" in said
    assert "The old and new series may both be there from 2027-01-04." in said


async def test_an_event_that_was_refused_or_recorded_is_not_in_doubt_later():
    for refused in (True, False):
        later = call("2", "list_events", first_day="2026-12-28", last_day="2026-12-28")
        bot = Bot(reply(call("1", "create_event", **NEW_EVENT), later))
        bot.google.before["list"] = [die]
        bot.google.before["insert"] = [http_error(400)] if refused else []
        said = await stuck_report(bot, "add the dentist on Monday at 14")
        assert "may have been" not in said
        assert ("No files were changed." in said) == refused
        assert ("Created the event Dentist" in said) != refused


async def test_reading_the_calendar_puts_nothing_in_doubt():
    bot = Bot(reply(call("1", "list_events", first_day="2026-12-28", last_day="2026-12-28")))
    bot.google.before["list"] = [die]
    said = await stuck_report(bot, "what is on Monday?")
    assert said.endswith("at step: list_events.\nNo files were changed.")


async def test_a_reminder_follows_an_event_that_moves():
    bot = Bot(
        reply(about_event("1", "create_event_reminder", minutes_before=30)),
        reply(text("I'll remind you at 13:30.")),
    )
    at = "2026-12-25T{}:00+01:00"
    bot.google.add("c1", "e", at.format("14:00"), at.format("15:00"), summary="Dentist")
    await bot.say("remind me half an hour before the dentist")
    assert '"remind_at": "2026-12-25 13:30"' in result(bot)

    # Moved by the owner, in Google Calendar.
    moved = {"start": {"dateTime": at.format("16:00")}, "end": {"dateTime": at.format("17:00")}}
    bot.google.events_by_id["e"] |= moved | {"etag": "1"}
    bot.clock.now = datetime(2026, 12, 25, 12, 30, tzinfo=UTC)  # 13:30 in Warsaw
    await bot.tick()
    assert bot.telegram.texts == ["I'll remind you at 13:30."]
    bot.clock.now = datetime(2026, 12, 25, 14, 30, tzinfo=UTC)
    await bot.tick()
    assert bot.telegram.texts[1:] == ["Reminder: Dentist at 16:00"]
    assert len(bot.claude.requests) == 2  # The tick doesn't use Claude.

    # Claude then knows what a reply to it is about.
    bot.claude.replies.append(reply(text("Good.")))
    await bot.say("on my way")
    assert "Reminder: Dentist at 16:00" in bot.claude.requests[-1]["messages"][-1]["content"]


async def test_pdf_sent_in_the_chat():
    bot = Bot(
        reply(call("1", "read_file", attachment_id="f1", question="What is it?")),
        reply(text("A bill for 214,37.")),
        reply(text("It is a bill for 214,37.")),
    )
    await bot.send_pdf("f1", make_pdf("Total: 214,37"))
    assert bot.telegram.texts == ["It is a bill for 214,37."]
    first, reader, last = bot.claude.requests
    assert '"attachment_id": "f1"' in first["messages"][0]["content"]
    assert reader["messages"][0]["content"][0]["type"] == "document"
    # Only the answer stays in the conversation, not the PDF.
    assert '"answer": "A bill for 214,37."' in last["messages"][-1]["content"][0]["content"]
    assert "document" not in json.dumps(last["messages"])
