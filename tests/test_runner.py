import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

import pytest

from assistant.agent import AgentError, AgentResult
from assistant.config import Limits
from assistant.drive import Folder
from assistant.models import CellChange, EditRecord
from assistant.runner import ClaudeAgent, Runner, RunRequest
from assistant.sheets import Sheets
from assistant.store import MemoryStore
from assistant.telegram import TelegramError
from assistant.tools import ToolContext, build_registry
from tests.fakes import ADA, PLANTS, WARSAW, FakeDrive, FakeTelegram, plant_sheets
from tests.test_agent import FakeClient, call
from tests.test_agent import reply as claude_reply

NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
SECRET = "watered my private calathea"
REQUEST = RunRequest("tg-1", SECRET, NOW, "chat")


class Clock:
    now = NOW
    held = False  # While real threads work, so that their speed doesn't matter.

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if self.held:
            await asyncio.sleep(0.001)
            return
        self.now += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class FakeAgent:
    """Works for `seconds` on the fake clock, calling `during` first, then answers or fails."""

    version = "v1"

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.seconds = 0.0
        self.during = None
        self.error: Exception | None = None
        self.answer = "Saved."
        self.calls: list[tuple[list, dict]] = []

    async def run(self, request, history, turn, elapsed, on_step) -> AgentResult:
        self.calls.append((history, turn))
        await on_step("read_sheet")
        if self.during:
            self.clock.held = True
            await self.during()
            self.clock.held = False
        while elapsed() < self.seconds:
            await asyncio.sleep(0)
        if self.error:
            raise self.error
        answer = {"role": "assistant", "content": self.answer}
        return AgentResult(self.answer, [turn, answer], 10, 5)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def agent(clock):
    return FakeAgent(clock)


@pytest.fixture
def fake():
    return plant_sheets()


@pytest.fixture
def sheets(fake, store, clock):
    drive = FakeDrive()
    drive.add(PLANTS, "Plants", "root")
    return Sheets(fake, Folder(drive, "root", 15), store, Limits(), clock)


@pytest.fixture
def runner(store, telegram, agent, sheets, clock):
    return Runner(store, telegram, agent, sheets, Limits(), clock, clock.sleep, zone=WARSAW)


async def history(store, clock) -> list[dict]:
    return (await store.current_conversation("v1", clock(), 4)).messages


def logged(caplog, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


async def save_d4(sheets) -> None:
    result = await sheets.change(
        "tg-1", PLANTS, "Sheet1", [CellChange("D4", "2026-12-18", "2026-12-25")]
    )
    assert result.status == "applied"


async def test_fast_run_is_quiet(runner, telegram, store, clock, agent, caplog):
    caplog.set_level(logging.INFO)
    await runner.handle(REQUEST)
    assert telegram.sent == [("Saved.", [])]
    assert (await store.get_run("tg-1")).status == "done"
    [(_, turn)] = agent.calls
    assert SECRET in turn["content"] and "2026-12-25 10:00" in turn["content"]
    assert await history(store, clock) == [turn, {"role": "assistant", "content": "Saved."}]
    assert "private" not in caplog.text


async def test_notice_at_15_s(runner, telegram, agent):
    agent.seconds = 30
    await runner.handle(REQUEST)
    assert telegram.texts == ["Still working on it.", "Saved."]


async def test_no_notice_just_before(runner, telegram, agent):
    agent.seconds = 13
    await runner.handle(REQUEST)
    assert telegram.texts == ["Saved."]


async def test_warning_at_60_s(runner, telegram, agent, caplog):
    caplog.set_level(logging.INFO)
    agent.seconds = 100
    await runner.handle(REQUEST)

    notice, (warning, buttons), reply = telegram.sent
    assert notice[0] == "Still working on it." and reply[0] == "Saved."
    assert SECRET in warning and "read sheet" in warning
    assert buttons == [("Stop", "stop:tg-1")]
    assert telegram.cleared == [2]  # The Stop button goes once there is nothing to stop.
    [record] = logged(caplog, logging.WARNING)
    assert "tg-1" in record and "elapsed=60" in record and "step=read_sheet" in record
    assert "private" not in caplog.text


async def test_stopped_at_180_s(runner, telegram, agent, sheets, store, caplog):
    agent.seconds = 1000
    agent.during = lambda: save_d4(sheets)
    await runner.handle(REQUEST)

    assert (await store.get_run("tg-1")).status == "stopped"
    [record] = logged(caplog, logging.ERROR)
    assert "tg-1" in record and "elapsed=180" in record and "step=read_sheet" in record
    assert "180 seconds" in telegram.texts[-1]
    assert "Saved: Plants, Sheet1: D4" in telegram.texts[-1]
    assert "private" not in caplog.text


async def test_stop_button_ends_run(runner, telegram, agent, store, clock, caplog):
    agent.seconds = 1000

    async def press_stop() -> None:
        while clock() < NOW + timedelta(seconds=70):
            await asyncio.sleep(0)
        await store.request_stop("tg-1")

    pressing = asyncio.create_task(press_stop())
    await runner.handle(REQUEST)
    await pressing
    assert clock() <= NOW + timedelta(seconds=72)
    assert (await store.get_run("tg-1")).status == "stopped"
    assert telegram.texts[-1] == "Stopped, as you asked.\nNo files were changed."
    # The user asked for it, so it needs no email.
    assert logged(caplog, logging.ERROR) == []


async def test_slow_store_does_not_hold_up_the_limit(
    runner, telegram, agent, store, clock, monkeypatch
):
    async def hang(run_id):
        await asyncio.sleep(60)

    monkeypatch.setattr(store, "get_run", hang)
    monkeypatch.setattr("assistant.runner.STORE_SECONDS", 0.001)
    monkeypatch.setattr("assistant.runner.CHECK_SECONDS", 0.001)
    agent.seconds = 1000
    await runner.handle(REQUEST)
    assert clock() == NOW + timedelta(seconds=180)
    assert "180 seconds" in telegram.texts[-1]


@pytest.mark.parametrize(
    ("in_sheet", "expected"),
    [
        ("2026-12-25", "Saved: Plants, Sheet1: D5"),
        ("2026-11-30", "Not saved: Plants, Sheet1: D5"),
        ("2020-01-01", "Not confirmed, please check: Plants, Sheet1: D5"),
    ],
)
async def test_interrupted_write_is_reported(
    in_sheet, expected, runner, telegram, agent, store, fake
):
    """The run is cut off after its write was logged but before the result was known."""

    async def cut_off() -> None:
        fake.put(PLANTS, "Sheet1", "D5", in_sheet)
        record = EditRecord(
            "e", "tg-1", "g", PLANTS, "Plants", "Sheet1", "D5", "46356", "2026-12-25", None,
            "writing", NOW,
        )  # fmt: skip
        await store.save_edit(record)

    agent.during = cut_off
    agent.seconds = 1000
    await runner.handle(REQUEST)
    assert telegram.texts[-1].splitlines()[-1] == expected


async def test_write_left_open_by_a_finished_run_is_reported(runner, telegram, agent, store, fake):
    async def store_failed() -> None:
        fake.put(PLANTS, "Sheet1", "D5", "2026-12-25")
        record = EditRecord(
            "e", "tg-1", "g", PLANTS, "Plants", "Sheet1", "D5", "46356", "2026-12-25", None,
            "writing", NOW,
        )  # fmt: skip
        await store.save_edit(record)

    agent.during, agent.answer = store_failed, "The tool failed."
    await store.add_note("They tapped Approve.")
    await runner.handle(REQUEST)
    assert telegram.texts[-1].startswith("The tool failed.")
    assert "Saved: Plants, Sheet1: D5" in telegram.texts[-1]
    note = await store.take_note()
    assert "D5" in note and "They tapped Approve." not in note  # Claude already has that one.


async def test_failed_run_not_added_to_history(runner, telegram, agent, sheets, store, clock):
    agent.error = AgentError("Claude isn't available right now.")
    agent.during = lambda: save_d4(sheets)
    await store.add_note("They tapped Approve.")
    await runner.handle(REQUEST)

    assert (await store.get_run("tg-1")).status == "failed"
    [text] = telegram.texts
    assert text == "Claude isn't available right now.\nSaved: Plants, Sheet1: D4"
    assert await history(store, clock) == []

    agent.error = agent.during = None
    await runner.handle(RunRequest("tg-2", "and now?", NOW, "chat"))
    turn = agent.calls[-1][1]["content"]
    assert SECRET in turn and "Sheet1: D4" in turn
    assert "They tapped Approve." in turn  # The failed run had taken this note.
    assert await store.take_note() is None


async def test_facts_only_in_first_turn(runner, agent, store):
    await store.set_fact("plants", "the Plants sheet")
    await runner.handle(REQUEST)
    await runner.handle(RunRequest("tg-2", "thanks", NOW, "chat"))
    first, second = agent.calls
    assert "the Plants sheet" in first[1]["content"]
    assert "the Plants sheet" not in second[1]["content"] and len(second[0]) == 2


async def test_duplicate_delivery_ignored(runner, telegram, agent):
    await runner.handle(REQUEST)
    await runner.handle(REQUEST)
    assert len(agent.calls) == 1 and telegram.texts == ["Saved."]


async def test_run_that_was_not_claimed_raises(runner, store, agent, monkeypatch):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(store, "claim_run", fail)
    with pytest.raises(ConnectionError):  # So that Cloud Tasks tries again.
        await runner.handle(REQUEST)
    assert agent.calls == []


async def test_daily_limit(runner, telegram, agent, store):
    for _ in range(100):
        await store.take_daily_slot(NOW.date(), 100)
    await runner.handle(REQUEST)
    assert agent.calls == []
    [text] = telegram.texts
    assert "100" in text and "midnight, Europe/Warsaw time" in text and "2026-12-26" in text
    assert (await store.get_run("tg-1")).status == "failed"


async def test_daily_limit_uses_the_owners_day(runner, agent, store, clock):
    clock.now = datetime(2026, 12, 25, 23, 30, tzinfo=UTC)  # 00:30 on the 26th in Warsaw
    for _ in range(100):
        await store.take_daily_slot(NOW.date(), 100)
    await runner.handle(REQUEST)
    assert len(agent.calls) == 1


async def test_unexpected_error_is_reported(runner, telegram, agent, store, caplog):
    agent.error = RuntimeError(SECRET)
    await runner.handle(REQUEST)
    [line] = logged(caplog, logging.ERROR)
    assert re.fullmatch(r"Run tg-1 failed: RuntimeError at runner\.py:\d+ in \w+", line)
    assert "private" not in caplog.text
    [text] = telegram.texts
    assert "went wrong" in text and "private" not in text
    assert (await store.get_run("tg-1")).status == "failed"


async def test_question_with_buttons_sends_nothing_more(runner, telegram, agent, store, clock):
    agent.answer = ""
    await runner.handle(REQUEST)
    assert telegram.sent == []
    assert len(await history(store, clock)) == 2


async def test_telegram_failure_never_ends_the_run(runner, telegram, agent, store, caplog):
    telegram.error = TelegramError("sendMessage", "ConnectError")
    agent.seconds = 100
    await runner.handle(REQUEST)
    assert (await store.get_run("tg-1")).status == "done"
    # Only the lost answer is worth an email.
    assert len(logged(caplog, logging.ERROR)) == 1


async def test_history_failure_does_not_hide_the_answer(
    runner, telegram, store, monkeypatch, caplog
):
    async def fail(*_):
        raise ValueError(SECRET)

    monkeypatch.setattr(store, "append_messages", fail)
    await runner.handle(REQUEST)
    assert telegram.texts == ["Saved."]
    assert (await store.get_run("tg-1")).status == "done"
    [line] = logged(caplog, logging.ERROR)
    assert line.startswith("Messages of tg-1 were not saved: ValueError at runner.py:")
    assert "You answered: Saved." in await store.take_note()


async def test_failed_step_save_is_not_fatal(runner, telegram, store, monkeypatch):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(store, "set_step", fail)
    await runner.handle(REQUEST)
    assert telegram.texts == ["Saved."]


# What a run did


async def test_edit_before_a_question_is_reported(runner, telegram, agent, sheets):
    agent.during, agent.answer = lambda: save_d4(sheets), ""
    await runner.handle(REQUEST)
    assert telegram.texts == ["Saved in Plants: Monstera deliciosa."]


async def test_settled_edit_before_a_question_is_reported_once(
    runner, telegram, agent, store, fake
):
    async def store_failed() -> None:
        fake.put(PLANTS, "Sheet1", "D5", "2026-12-25")
        record = EditRecord(
            "e", "tg-1", "g", PLANTS, "Plants", "Sheet1", "D5", "46356", "2026-12-25", None,
            "writing", NOW,
        )  # fmt: skip
        await store.save_edit(record)

    agent.during, agent.answer = store_failed, ""
    await runner.handle(REQUEST)
    assert telegram.texts == ["Saved in Plants: 1 row."]
    assert "D5" in await store.take_note()


async def test_question_reports_only_what_he_has_not_seen(runner, telegram, agent, store):
    async def during() -> None:
        await store.record_action("tg-1", "Saved the reminder Pills, next at 2026-12-26 09:30.")
        await store.record_action("tg-1", "Asked: Which plants?")

    agent.during, agent.answer = during, ""
    await runner.handle(REQUEST)
    assert telegram.texts == ["Saved the reminder Pills, next at 2026-12-26 09:30."]


@pytest.mark.parametrize("ending", ["error", "limit", "stop"])
async def test_saved_reminder_is_named_when_a_run_fails(runner, telegram, agent, store, ending):
    async def during() -> None:
        await store.record_action("tg-1", "Saved the reminder Pills, next at 2026-12-26 09:30.")
        if ending == "stop":
            await store.request_stop("tg-1")

    agent.during = during
    if ending == "error":
        agent.error = AgentError("Claude isn't available right now.")
    else:
        agent.seconds = 1000
    await runner.handle(REQUEST)
    for text in (telegram.texts[-1], await store.take_note()):
        assert "Saved the reminder Pills" in text
        assert "No files were changed" not in text


async def test_an_event_in_doubt_is_named_when_a_run_fails(runner, telegram, agent, store):
    doubt = "The new event Dentist may have been saved. Please check the calendar."
    agent.during = lambda: store.set_unsure("tg-1", doubt)
    agent.error = AgentError("No.")
    await runner.handle(REQUEST)
    assert telegram.texts[-1] == f"No.\n{doubt}"


async def test_saved_reminder_is_named_even_if_the_sheet_cannot_be_checked(
    runner, telegram, agent, store, sheets, monkeypatch
):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(sheets, "reconcile", fail)
    agent.during = lambda: store.record_action("tg-1", "Saved the fact plants.")
    agent.error = AgentError("No.")
    await runner.handle(REQUEST)
    assert "couldn't check" in telegram.texts[-1] and "Saved the fact" in telegram.texts[-1]


async def test_request_text_is_kept_with_the_run(runner, store):
    await runner.handle(REQUEST)
    assert (await store.get_run("tg-1")).request == SECRET


async def test_question_is_saved_with_the_request(store, telegram, sheets, clock):
    client = FakeClient(
        claude_reply(call("1", "ask_choice", question="Which?", options=["A", "B"]))
    )

    def context(run_id: str) -> ToolContext:
        return ToolContext(run_id, sheets, None, store, telegram, None, clock, owner=ADA)

    claude = ClaudeAgent(client, build_registry(), context, Limits(), "the instructions")
    await Runner(store, telegram, claude, sheets, Limits(), clock, clock.sleep, zone=WARSAW).handle(
        REQUEST
    )
    prompt = await store.get_prompt(telegram.button("A").split(":")[1])
    assert (prompt.question, prompt.request) == ("Which?", SECRET)


# Delivery


class FlakyTelegram(FakeTelegram):
    """Fails the sends with these numbers, counting from 1."""

    def __init__(self, *failing: int, status: int | None = None) -> None:
        super().__init__()
        self.failing, self.status, self.tries = failing, status, 0

    async def send(self, text, buttons=None) -> int:
        self.tries += 1
        if self.tries in self.failing:
            raise TelegramError("sendMessage", "failed", self.status)
        return await super().send(text, buttons)


def with_telegram(telegram, store, agent, sheets, clock) -> Runner:
    return Runner(store, telegram, agent, sheets, Limits(), clock, clock.sleep, zone=WARSAW)


@pytest.mark.parametrize("status", [None, 429, 502])
async def test_reply_is_tried_again(store, agent, sheets, clock, status):
    telegram = FlakyTelegram(1, 2, status=status)
    await with_telegram(telegram, store, agent, sheets, clock).handle(REQUEST)
    assert telegram.texts == ["Saved."]
    assert await store.lease_replies(clock(), 60) == []


async def test_only_the_unsent_parts_are_tried_again(store, agent, sheets, clock):
    agent.answer = "a" * 4096 + "b" * 100
    telegram = FlakyTelegram(2)
    await with_telegram(telegram, store, agent, sheets, clock).handle(REQUEST)
    assert telegram.texts == ["a" * 4096, "b" * 100]


async def test_undelivered_reply_is_kept(store, agent, sheets, clock, caplog):
    agent.answer = "a" * 4096 + "b" * 100
    telegram = FlakyTelegram(*range(2, 50))
    await with_telegram(telegram, store, agent, sheets, clock).handle(REQUEST)
    assert telegram.tries == 4
    [kept] = await store.lease_replies(clock(), 60)
    assert (kept.id, kept.text) == ("tg-1", "b" * 100)
    assert (await store.get_run("tg-1")).status == "done"
    assert len(logged(caplog, logging.ERROR)) == 1


async def test_refused_reply_is_not_tried_at_once(store, agent, sheets, clock):
    telegram = FlakyTelegram(*range(1, 50), status=403)
    await with_telegram(telegram, store, agent, sheets, clock).handle(REQUEST)
    assert telegram.tries == 1
    assert len(await store.lease_replies(clock(), 60)) == 1


async def test_run_stays_open_if_its_reply_was_neither_sent_nor_kept(
    runner, telegram, store, monkeypatch
):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(store, "save_reply", fail)
    telegram.error = TelegramError("sendMessage", "ConnectError")
    await runner.handle(REQUEST)
    assert (await store.get_run("tg-1")).status == "running"  # So that /tick reports it.


# A store that doesn't answer


async def hang(*_, **__) -> None:
    await asyncio.sleep(60)


@pytest.fixture
def short_waits(monkeypatch):
    monkeypatch.setattr("assistant.runner.STORE_SECONDS", 0.01)
    monkeypatch.setattr("assistant.runner.CHECK_SECONDS", 0.01)


@pytest.mark.parametrize("name", ["take_daily_slot", "current_conversation", "take_note"])
async def test_stall_before_the_work_is_noticed_and_stopped(
    runner, telegram, store, clock, monkeypatch, name
):
    monkeypatch.setattr(store, name, hang)
    async with asyncio.timeout(5):
        await runner.handle(REQUEST)
    notice, warning, stopped = telegram.texts
    assert notice == "Still working on it." and "taking long" in warning
    assert "180 seconds" in stopped
    assert clock() == NOW + timedelta(seconds=180)


@pytest.mark.parametrize("name", ["edits_for_run", "add_note", "get_run", "finish_run"])
async def test_stall_after_a_stop_does_not_hold_up_the_message(
    runner, telegram, agent, store, monkeypatch, short_waits, name
):
    monkeypatch.setattr(store, name, hang)
    agent.seconds = 1000
    async with asyncio.timeout(5):
        await runner.handle(REQUEST)
    assert "180 seconds" in telegram.texts[-1]
    if name in ("edits_for_run", "get_run"):
        assert "couldn't check whether it changed anything" in telegram.texts[-1]
        assert "Please check the sheet or the calendar." in telegram.texts[-1]


@pytest.mark.parametrize("name", ["append_messages", "edits_for_run", "finish_run"])
async def test_stall_after_the_answer_does_not_hold_it_up(
    runner, telegram, store, monkeypatch, short_waits, name
):
    monkeypatch.setattr(store, name, hang)
    async with asyncio.timeout(5):
        await runner.handle(REQUEST)
    assert telegram.texts == ["Saved."]


async def test_unchecked_question_says_so(runner, telegram, agent, store, monkeypatch, short_waits):
    monkeypatch.setattr(store, "edits_for_run", hang)
    agent.answer = ""
    async with asyncio.timeout(5):
        await runner.handle(REQUEST)
    [text] = telegram.texts
    assert "couldn't check" in text
