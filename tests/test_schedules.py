import asyncio
import logging
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.calendars import Calendars
from assistant.config import Limits
from assistant.drive import Folder
from assistant.events import from_google, version
from assistant.models import (
    CellChange,
    EditRecord,
    PendingEdit,
    PendingEvent,
    PendingFile,
    Repeat,
    Reply,
    Schedule,
    SheetCheck,
)
from assistant.schedules import NotSaved, Schedules, next_time
from assistant.sheets import Sheets
from assistant.store import MemoryStore
from assistant.telegram import Button, TelegramError
from tests.fakes import PLANTS, WARSAW, FakeCalendar, FakeDrive, http_error, plant_sheets

TAB = "Sheet1"
NINE = Repeat("day", time(9))


def warsaw(day: str, at: str = "09:00") -> datetime:
    return datetime.fromisoformat(f"{day}T{at}").replace(tzinfo=WARSAW)


class Clock:
    """Set `step` to move on with each look, as real time does."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.step = timedelta()

    def __call__(self) -> datetime:
        self.now += self.step
        return self.now


class FakeTelegram:
    """Set `error` to fail every message, or `refuse` to fail those containing a text."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[Button]]] = []
        self.error: Exception | None = None
        self.refuse: str | None = None

    async def send(self, text: str, buttons: list[list[Button]] | None = None) -> int:
        if self.error:
            raise self.error
        if self.refuse and self.refuse in text:
            raise TelegramError("sendMessage", "status 400", 400)
        self.sent.append((text, [b for row in buttons or [] for b in row]))
        return len(self.sent)

    def button(self, label: str, message: int = -1) -> str:
        """The ID in a button's data."""
        [data] = [b.data for b in self.sent[message][1] if b.label == label]
        return data.partition(":")[2]


@pytest.fixture
def clock():
    return Clock(warsaw("2026-12-25"))


@pytest.fixture
def telegram():
    return FakeTelegram()


@pytest.fixture
def fake():
    return plant_sheets()


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def sheets(fake, store, clock):
    drive = FakeDrive()
    drive.add(PLANTS, "Plants", "root")
    return Sheets(fake, Folder(drive, "root", 15), store, Limits(), clock)


@pytest.fixture
def google():
    return FakeCalendar()


@pytest.fixture
def schedules(store, sheets, telegram, clock, google):
    calendars = Calendars(google, ["c1"], "bot@example.com", 15, WARSAW)
    return Schedules(store, sheets, telegram, clock, zone=WARSAW, calendars=calendars)


def watering(next_at: datetime, repeat: Repeat | None = NINE, **changes) -> Schedule:
    check = SheetCheck(PLANTS, TAB, 3, "A", "E", "D", "Needs water")
    check = replace(check, **changes)
    return Schedule("water", "Plant check", "sheet_check", next_at, repeat, check=check)


def reminder(next_at: datetime, repeat: Repeat | None = None, id: str = "call") -> Schedule:
    return Schedule(id, "Dentist", "reminder", next_at, repeat, text="Call the dentist")


# Next run


@pytest.mark.parametrize(
    ("before", "after", "utc_before", "utc_after"),
    [("2027-03-27", "2027-03-28", 8, 7), ("2027-10-30", "2027-10-31", 7, 8)],
)
def test_nine_stays_nine_across_clock_change(before, after, utc_before, utc_after):
    first = next_time(NINE, warsaw(before, "00:00"), WARSAW)
    second = next_time(NINE, first, WARSAW)
    assert first == warsaw(before) and first.astimezone(UTC).hour == utc_before
    assert second == warsaw(after) and second.astimezone(UTC).hour == utc_after


def test_missing_local_time_moves_forward():
    repeat = Repeat("day", time(2, 30))
    moved = next_time(repeat, warsaw("2027-03-27", "12:00"), WARSAW)
    assert moved.astimezone(UTC) == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)
    assert moved.isoformat() == "2027-03-28T03:30:00+02:00"
    assert next_time(repeat, moved, WARSAW) == warsaw("2027-03-29", "02:30")


def test_repeated_local_time_runs_once():
    repeat = Repeat("day", time(2, 30))
    first = next_time(repeat, warsaw("2027-10-30", "12:00"), WARSAW)
    assert first.astimezone(UTC) == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)
    assert next_time(repeat, first, WARSAW) == warsaw("2027-11-01", "02:30")


def test_monthly_31st_uses_last_day():
    repeat = Repeat("month", time(9), day=31)
    at, days = warsaw("2027-01-01"), []
    for _ in range(4):
        at = next_time(repeat, at, WARSAW)
        days.append(at.date().isoformat())
    assert days == ["2027-01-31", "2027-02-28", "2027-03-31", "2027-04-30"]


def test_weekly_uses_the_chosen_days():
    repeat = Repeat("week", time(9), weekdays=[0, 4])  # 2026-12-25 is a Friday.
    assert next_time(repeat, warsaw("2026-12-25", "08:59"), WARSAW) == warsaw("2026-12-25")
    assert next_time(repeat, warsaw("2026-12-25"), WARSAW) == warsaw("2026-12-28")


@pytest.mark.parametrize(
    ("zone", "after", "expected"),
    [
        # 23:45 UTC on the 25th is already 05:15 on the 26th in Kolkata.
        ("Asia/Kolkata", "2026-12-25T23:45+00:00", "2026-12-26T03:30+00:00"),
        # 03:00 UTC on the 26th is still 22:00 on the 25th in New York.
        ("America/New_York", "2026-12-26T03:00+00:00", "2026-12-26T14:00+00:00"),
        # New York's clocks change on 2027-03-14, two weeks before Europe's.
        ("America/New_York", "2027-03-13T15:00+00:00", "2027-03-14T13:00+00:00"),
    ],
)
def test_nine_is_nine_in_the_owners_zone(zone, after, expected):
    found = next_time(NINE, datetime.fromisoformat(after), ZoneInfo(zone))
    assert found == datetime.fromisoformat(expected) and found.hour == 9


def test_next_time_reads_utc_as_local_time():
    after = datetime(2026, 12, 25, 23, 30, tzinfo=UTC)  # 00:30 on the 26th in Warsaw
    assert next_time(Repeat("day", time(0, 15)), after, WARSAW) == warsaw("2026-12-27", "00:15")


@pytest.mark.parametrize("repeat", [Repeat("week", time(9)), Repeat("month", time(9))])
def test_incomplete_repeat_is_refused(repeat):
    with pytest.raises(ValueError):
        next_time(repeat, warsaw("2026-12-25"), WARSAW)


# Tick


async def test_nothing_due_sends_nothing(schedules, store, telegram, clock):
    clock.now = warsaw("2026-12-24")
    await store.save_schedule(watering(clock.now))
    await store.save_schedule(reminder(warsaw("2026-12-24", "09:01")))
    await schedules.tick()
    assert telegram.sent == []
    later, check = await store.schedules()
    assert later.next_at == warsaw("2026-12-24", "09:01")
    assert check.next_at == warsaw("2026-12-25") and check.lease_until is None


async def test_due_plants_in_one_message(schedules, store, telegram, clock):
    # Still the 25th in UTC, but the 26th in Warsaw.
    clock.now = datetime(2026, 12, 25, 23, 30, tzinfo=UTC)
    await store.save_schedule(watering(clock.now))
    await schedules.tick()
    [(text, buttons)] = telegram.sent
    assert text.splitlines() == [
        "Plant check",
        "Needs water:",
        "- Monstera deliciosa (2026-12-25)",
        "- Philodendron (2026-12-26)",
        "- Sansevieria (2026-12-26)",
        "- Calathea (2026-12-26)",
    ]
    assert [b.label for b in buttons] == ["Done", "Tomorrow"]
    assert [b.data.partition(":")[0] for b in buttons] == ["done", "tomorrow"]


async def test_water_and_fertiliser_have_their_own_messages(
    schedules, store, telegram, fake, clock
):
    """One Done button for both would record fertilising when only watering was done."""
    await store.save_schedule(watering(clock.now))
    feeding = watering(clock.now, due_col="H", done_col="F", label="Needs fertiliser")
    await store.save_schedule(replace(feeding, id="feed"))
    fed = {row: fake.shown(PLANTS, TAB, f"F{row}") for row in range(4, 13)}
    await schedules.tick()
    assert len(telegram.sent) == 2
    [number] = [n for n, (text, _) in enumerate(telegram.sent) if "Needs water:" in text]
    assert "Needs fertiliser:" in telegram.sent[1 - number][0]
    await schedules.done(telegram.button("Done", number), clock.now)
    assert fake.writes == [("D4", "2026-12-25")]
    assert fed == {row: fake.shown(PLANTS, TAB, f"F{row}") for row in range(4, 13)}


async def test_unreadable_date_is_mentioned(schedules, store, telegram, fake, clock):
    fake.put(PLANTS, TAB, "E5", "=X", "#REF!")
    clock.now = warsaw("2026-12-24")
    await store.save_schedule(watering(clock.now))
    await schedules.tick()
    [(text, buttons)] = telegram.sent
    assert "Zamioculcas (#REF!)" in text and "Monstera" not in text
    assert buttons == []


async def test_plant_without_a_due_date_is_named(schedules, store, telegram, fake, clock):
    fake.files[PLANTS][TAB].rows = 13
    fake.put(PLANTS, TAB, "A13", "Kaktus")
    await store.save_schedule(watering(clock.now))
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert text.splitlines()[-1] == "No date in column E: Kaktus."


async def test_plant_without_a_due_date_sends_nothing_alone(
    schedules, store, telegram, fake, clock
):
    fake.files[PLANTS][TAB].rows = 13
    fake.put(PLANTS, TAB, "A13", "Kaktus")
    clock.now = warsaw("2026-12-24")
    await store.save_schedule(watering(clock.now))
    await schedules.tick()
    assert telegram.sent == []


async def test_claude_learns_what_was_sent(schedules, store, clock):
    await store.save_schedule(reminder(clock.now))
    await store.save_schedule(watering(clock.now, tab="Renamed"))
    await schedules.tick()
    note = await store.take_note()
    assert "Dentist" in note and "Reminder: Call the dentist" in note
    assert "2026-12-25 09:00" in note and "couldn't run Plant check" in note


async def test_unsaved_note_does_not_send_again(schedules, store, telegram, clock):
    async def fail(text):
        raise ConnectionError

    store.add_note = fail
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    clock.now += timedelta(minutes=5)
    await schedules.tick()
    assert len(telegram.sent) == 1 and await store.schedules() == []


async def test_reminder_is_sent_once(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    await schedules.tick()
    [(text, buttons)] = telegram.sent
    assert text == "Reminder: Call the dentist"
    assert [b.label for b in buttons] == ["Done", "Snooze"]
    assert await store.schedules() == []


async def test_failed_send_is_retried(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now, NINE))
    telegram.error = TelegramError("sendMessage", "ReadTimeout")
    await schedules.tick()
    [waiting] = await store.schedules()
    assert waiting.next_at == clock.now

    telegram.error = None
    clock.now += timedelta(minutes=1)
    await schedules.tick()
    assert len(telegram.sent) == 1
    [sent] = await store.schedules()
    assert sent.next_at == warsaw("2026-12-26")


async def test_one_failure_does_not_stop_others(schedules, store, telegram, clock):
    bad = replace(reminder(clock.now, id="bad"), text="refuse this")
    await store.save_schedule(bad)
    await store.save_schedule(watering(clock.now, tab="Gone"))
    await store.save_schedule(reminder(clock.now, id="good"))
    telegram.refuse = "refuse this"
    await schedules.tick()
    assert "Reminder: Call the dentist" in [text for text, _ in telegram.sent]
    assert [s.id for s in await store.schedules()] == ["bad", "water"]


async def test_late_is_marked_and_merged(schedules, store, telegram, clock):
    await store.save_schedule(reminder(warsaw("2026-12-22"), NINE))
    clock.now = warsaw("2026-12-25", "08:00")
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert text.startswith("Late: this was due 2026-12-22 09:00.")
    assert "Call the dentist" in text
    [schedule] = await store.schedules()
    assert schedule.next_at == warsaw("2026-12-25")


async def test_broken_check_is_reported_once(schedules, store, telegram, clock):
    await store.save_schedule(watering(clock.now, tab="Renamed"))
    for _ in range(5):
        await schedules.tick()
        clock.now += timedelta(minutes=1)
    [(text, _)] = telegram.sent
    assert "Plant check" in text and "no tab named Renamed" in text
    assert "2026-12-26 09:00" in text

    clock.now = warsaw("2026-12-26")
    await schedules.tick()
    assert len(telegram.sent) == 2


@pytest.mark.parametrize("repeat", [None, Repeat("week", time(9), weekdays=[4])])
async def test_broken_check_is_tried_again_tomorrow(schedules, store, telegram, clock, repeat):
    await store.save_schedule(watering(clock.now, repeat, tab="Renamed"))
    await schedules.tick()
    [schedule] = await store.schedules()
    assert schedule.next_at == warsaw("2026-12-26")


async def test_check_without_any_dates_is_broken(schedules, store, telegram, clock):
    await store.save_schedule(watering(clock.now, due_col="G"))
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert "no dates in column G" in text


async def test_empty_sheet_is_quiet(schedules, store, telegram, fake, clock):
    fake.add_tab(PLANTS, "Empty")
    await store.save_schedule(watering(clock.now, tab="Empty"))
    await schedules.tick()
    assert telegram.sent == []


async def test_brief_google_failure_is_retried_quietly(schedules, store, telegram, fake, clock):
    await store.save_schedule(watering(clock.now))
    fake.error = http_error(503)
    await schedules.tick()
    assert telegram.sent == []
    fake.error = None
    clock.now += timedelta(minutes=1)
    await schedules.tick()
    assert "Monstera" in telegram.sent[0][0]


async def test_long_google_failure_is_reported(schedules, store, telegram, fake, clock):
    await store.save_schedule(watering(clock.now))
    fake.error = http_error(503)
    for _ in range(90):
        await schedules.tick()
        clock.now += timedelta(minutes=1)
    [(text, _)] = telegram.sent
    assert "couldn't run" in text


async def test_cancelled_while_sending_stays_cancelled(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now, NINE))
    send = telegram.send

    async def cancel_then_send(*args):
        await store.delete_schedule("call")
        return await send(*args)

    telegram.send = cancel_then_send
    await schedules.tick()
    assert await store.schedules() == []


async def test_moved_while_sending_keeps_the_new_time(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now))
    moved = reminder(warsaw("2026-12-30"))
    send = telegram.send

    async def move_then_send(*args):
        await store.save_schedule(moved)
        return await send(*args)

    telegram.send = move_then_send
    await schedules.tick()
    assert [s.next_at for s in await store.schedules()] == [moved.next_at]


@pytest.mark.parametrize("repeat", [None, NINE])
async def test_cancelled_just_before_the_move_stays_cancelled(schedules, store, clock, repeat):
    await store.save_schedule(reminder(clock.now, repeat))
    read, move = store.schedules, store.move_schedule

    async def read_then_cancel():
        found = await read()
        await store.delete_schedule("call")
        return found

    async def cancel_then_move(*args):
        await store.delete_schedule("call")
        return await move(*args)

    store.schedules, store.move_schedule = read_then_cancel, cancel_then_move
    await schedules.tick()
    assert await read() == []


# Undelivered replies


async def test_undelivered_reply_is_sent_once(schedules, store, telegram, clock):
    await store.save_reply(Reply("tg-1", "Watered.", clock.now, clock.now))
    telegram.error = TelegramError("sendMessage", "ReadTimeout")
    await schedules.tick()
    telegram.error = None
    for _ in range(3):
        clock.now += timedelta(minutes=2)
        await schedules.tick()
    [(text, _)] = telegram.sent
    assert text == "Watered."


async def test_reply_refused_for_a_day_is_given_up(schedules, store, telegram, clock, caplog):
    await store.save_reply(Reply("tg-1", "Watered.", clock.now, clock.now))
    telegram.error = TelegramError("sendMessage", "refused", 400)
    clock.now += timedelta(hours=23)
    await schedules.tick()
    assert "given up" not in caplog.text
    clock.now += timedelta(hours=1)
    await schedules.tick()
    assert "given up" in caplog.text
    telegram.error = None
    clock.now += timedelta(hours=1)
    await schedules.tick()
    assert telegram.sent == []


async def test_late_reply_is_marked(schedules, store, telegram, clock):
    await store.save_reply(Reply("tg-1", "Watered.", clock.now, clock.now))
    clock.now += timedelta(minutes=10)
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert text == "Late: this message is from 2026-12-25 09:00.\nWatered."


async def test_long_reply_continues_where_it_failed(schedules, store, telegram, clock):
    await store.save_reply(Reply("tg-1", "a" * 4000 + "\n" + "b" * 4000, clock.now, clock.now))
    telegram.refuse = "b"
    await schedules.tick()
    telegram.refuse = None
    clock.now += timedelta(minutes=2)
    await schedules.tick()
    assert [text for text, _ in telegram.sent] == ["a" * 4000, "b" * 4000]


async def test_one_failed_reply_does_not_stop_others(schedules, store, telegram, clock):
    await store.save_reply(Reply("1", "refuse this", clock.now, clock.now))
    await store.save_reply(Reply("2", "Watered.", clock.now, clock.now))
    telegram.refuse = "refuse this"
    await schedules.tick()
    assert [text for text, _ in telegram.sent] == ["Watered."]


# Done


async def send_check(schedules, store, clock, day: str = "2026-12-26") -> None:
    clock.now = warsaw(day)
    await store.save_schedule(watering(clock.now))
    await schedules.tick()


async def test_done_uses_tap_date(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock, "2026-12-25")
    tapped = datetime(2026, 12, 25, 23, 10, tzinfo=UTC)  # 00:10 on the 26th in Warsaw
    clock.now = tapped
    reply = await schedules.done(telegram.button("Done"), tapped)
    assert fake.writes == [("D4", "2026-12-26")]
    assert "2026-12-26" in reply and "Monstera deliciosa" in reply


async def test_done_twice_writes_once_and_can_be_undone(
    schedules, sheets, store, telegram, fake, clock
):
    await send_check(schedules, store, clock)
    id = telegram.button("Done")
    replies = await asyncio.gather(*(schedules.done(id, clock.now) for _ in range(2)))
    assert len(fake.writes) == 4
    assert sum("already used or has expired" in r for r in replies) == 1
    assert (await sheets.undo("r2")).status == "applied"
    assert fake.shown(PLANTS, TAB, "D8") == "2026-12-19"


async def test_done_skips_rows_updated_since(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock)
    fake.put(PLANTS, TAB, "D8", "2026-12-25")
    reply = await schedules.done(telegram.button("Done"), clock.now)
    assert [cell for cell, _ in fake.writes] == ["D4", "D9", "D10"]
    assert fake.shown(PLANTS, TAB, "D8") == "2026-12-25"
    assert "Skipped, updated since: Philodendron" in reply


async def test_done_when_all_were_updated(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock, "2026-12-25")
    fake.put(PLANTS, TAB, "D4", "2026-12-25")
    reply = await schedules.done(telegram.button("Done"), clock.now)
    assert fake.writes == []
    assert "Recorded" not in reply and "Monstera deliciosa" in reply


async def test_done_refuses_if_rows_moved(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock)
    fake.put(PLANTS, TAB, "A8", "Ficus lyrata")
    reply = await schedules.done(telegram.button("Done"), clock.now)
    assert fake.writes == []
    assert "moved" in reply and "Nothing was recorded" in reply


async def test_done_on_reminder_only_acknowledges(schedules, store, telegram, fake, clock):
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    assert await schedules.done(telegram.button("Done"), clock.now) == "Done."
    assert fake.writes == []


async def test_done_expires_after_a_day(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock)
    reply = await schedules.done(telegram.button("Done"), clock.now + timedelta(hours=24))
    assert "expired" in reply and fake.writes == []


@pytest.mark.parametrize("when", ["error", "write_error"])
async def test_done_works_again_after_google_failure(schedules, store, telegram, fake, clock, when):
    await send_check(schedules, store, clock)
    id = telegram.button("Done")
    setattr(fake, when, http_error(503))
    with pytest.raises(NotSaved, match="Nothing was recorded"):
        await schedules.done(id, clock.now)
    setattr(fake, when, None)
    assert "Recorded" in await schedules.done(id, clock.now)
    assert fake.shown(PLANTS, TAB, "D4") == "2026-12-26"


async def test_done_explains_a_renamed_tab(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock)
    fake.files[PLANTS]["Plants 2027"] = fake.files[PLANTS].pop(TAB)
    fake.files[PLANTS]["Plants 2027"].title = "Plants 2027"
    with pytest.raises(NotSaved, match="no tab named Sheet1"):
        await schedules.done(telegram.button("Done"), clock.now)


async def test_done_saved_but_not_logged_is_reported_as_saved(
    schedules, store, telegram, fake, clock
):
    await send_check(schedules, store, clock)
    save, failed = store.save_edit, []

    async def fail_once_after_write(edit):
        if fake.writes and not failed:
            failed.append(edit)
            raise ConnectionError
        await save(edit)

    store.save_edit = fail_once_after_write
    id = telegram.button("Done")
    assert "Recorded 2026-12-26" in await schedules.done(id, clock.now)
    assert "already used" in await schedules.done(id, clock.now)
    assert len(fake.writes) == 4


async def test_done_on_formula_asks_first(schedules, sheets, store, telegram, fake, clock):
    fake.put(PLANTS, TAB, "D4", "=TODAY()-7", date(2026, 12, 18))
    await send_check(schedules, store, clock, "2026-12-25")
    await schedules.done(telegram.button("Done"), clock.now)
    assert fake.writes == []
    text, buttons = telegram.sent[-1]
    assert "Plants" in text and "D4" in text and "2026-12-18" in text and "2026-12-25" in text
    assert [b.data.partition(":")[0] for b in buttons] == ["approve", "cancel"]
    assert (await sheets.approve("r", telegram.button("Approve"))).status == "applied"


# Snooze


async def test_snoozed_reminder_comes_back(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    id = telegram.button("Snooze")
    assert "2026-12-25 10:00" in await schedules.snooze(id)
    assert "already used" in await schedules.snooze(id)
    assert len(await store.schedules()) == 1

    clock.now += timedelta(hours=1)
    await schedules.tick()
    assert [text for text, _ in telegram.sent] == ["Reminder: Call the dentist"] * 2
    assert await store.schedules() == []


async def test_snooze_tapped_before_the_schedule_is_deleted(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now))
    send = telegram.send

    async def send_then_tap(*args):
        await send(*args)
        assert "10:00" in await schedules.snooze(telegram.button("Snooze"))

    telegram.send = send_then_tap
    await schedules.tick()
    assert [s.next_at for s in await store.schedules()] == [warsaw("2026-12-25", "10:00")]


async def test_snooze_keeps_the_recurring_schedule(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now, NINE))
    await schedules.tick()
    await schedules.snooze(telegram.button("Snooze"), warsaw("2026-12-25", "15:00"))
    once, daily = await store.schedules()
    assert (once.next_at, once.repeat) == (warsaw("2026-12-25", "15:00"), None)
    assert (daily.id, daily.next_at, daily.repeat) == ("call", warsaw("2026-12-26"), NINE)


async def test_tomorrow_on_daily_check_adds_nothing(schedules, store, telegram, clock):
    await send_check(schedules, store, clock)
    assert "2026-12-27 09:00" in await schedules.snooze(telegram.button("Tomorrow"))
    [daily] = await store.schedules()
    assert daily.next_at == warsaw("2026-12-27")


@pytest.mark.parametrize("repeat", [None, Repeat("week", time(9), weekdays=[4])])
async def test_tomorrow_on_other_checks_runs_tomorrow(schedules, store, telegram, clock, repeat):
    await store.save_schedule(watering(clock.now, repeat))
    await schedules.tick()
    clock.now = warsaw("2026-12-25", "18:00")
    assert "2026-12-26 09:00" in await schedules.snooze(telegram.button("Tomorrow"))
    clock.now = warsaw("2026-12-26")
    await schedules.tick()
    assert "Philodendron" in telegram.sent[1][0]
    assert len(await store.schedules()) == (1 if repeat else 0)


async def test_snooze_by_schedule_moves_the_next_run(schedules, store, telegram, clock):
    await store.save_schedule(reminder(warsaw("2026-12-26"), NINE))
    await schedules.snooze("call", warsaw("2026-12-26", "12:00"))
    [schedule] = await store.schedules()
    assert schedule.next_at == warsaw("2026-12-26", "12:00") and schedule.repeat == NINE


async def test_snooze_works_again_after_store_failure(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    id, claim = telegram.button("Snooze"), store.claim_notice

    async def fail(*args):
        raise ConnectionError

    store.claim_notice = fail
    with pytest.raises(NotSaved):
        await schedules.snooze(id)
    store.claim_notice = claim
    assert "10:00" in await schedules.snooze(id)


async def test_snooze_is_kept_if_the_service_dies_after_the_claim(
    schedules, store, telegram, clock
):
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    id, claim = telegram.button("Snooze"), store.claim_notice

    async def claim_then_die(*args):
        await claim(*args)
        raise asyncio.CancelledError

    store.claim_notice = claim_then_die
    with pytest.raises(asyncio.CancelledError):
        await schedules.snooze(id)
    store.claim_notice = claim
    assert "already used" in await schedules.snooze(id)  # Telegram sends the tap again.
    clock.now += timedelta(hours=1)
    await schedules.tick()
    assert [text for text, _ in telegram.sent] == ["Reminder: Call the dentist"] * 2


async def test_snooze_by_schedule_does_not_bring_back_a_cancelled_one(schedules, store, clock):
    await store.save_schedule(reminder(warsaw("2026-12-26"), NINE))
    read = store.schedules

    async def read_then_cancel():
        found = await read()
        await store.delete_schedule("call")
        return found

    store.schedules = read_then_cancel
    assert "already used" in await schedules.snooze("call", warsaw("2026-12-26", "12:00"))
    assert await read() == []


# Buttons whose work was cut off


async def test_finished_buttons_are_not_reported(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock)
    await schedules.done(telegram.button("Done"), clock.now)
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    await schedules.done(telegram.button("Done"), clock.now)
    # The daily check comes back tomorrow anyway, so this saves no copy.
    await store.save_schedule(replace(watering(clock.now, label="Feed"), id="feed"))
    await schedules.tick()
    await schedules.snooze(telegram.button("Tomorrow"))
    clock.now += timedelta(minutes=10)
    assert await store.unfinished_claims(clock.now, 0) == []


async def test_done_opened_again_is_not_reported(schedules, store, telegram, fake, clock):
    await send_check(schedules, store, clock)
    fake.error = http_error(503)
    with pytest.raises(NotSaved):
        await schedules.done(telegram.button("Done"), clock.now)
    notice = await store.get_notice(telegram.button("Done"))
    assert not notice.used and notice.claimed_at is None


async def test_done_cut_off_during_the_write_is_reported_once(
    schedules, sheets, store, telegram, fake, clock
):
    await send_check(schedules, store, clock, "2026-12-25")
    id = telegram.button("Done")
    await store.claim_notice(id, clock.now)
    # The service died after this write reached the sheet but before it was logged.
    fake.put(PLANTS, TAB, "D4", "2026-12-25")
    cut_off = EditRecord(
        "e", f"done:{id}", "g", PLANTS, "Plants", TAB, "D4", "46374", "2026-12-25", None,
        "writing", clock.now,
    )  # fmt: skip
    await store.save_edit(cut_off)
    clock.now += timedelta(seconds=329)
    await schedules.tick()
    assert len(telegram.sent) == 1

    await store.take_note()
    clock.now += timedelta(seconds=1)
    telegram.error = TelegramError("sendMessage", "ConnectError")
    await schedules.tick()
    telegram.error = None
    for _ in range(3):
        clock.now += timedelta(minutes=2)
        await schedules.tick()
    [_, (text, _)] = telegram.sent
    assert "Monstera deliciosa" in text and "Saved: Plants, Sheet1: D4" in text
    assert "Saved: Plants, Sheet1: D4" in await store.take_note()
    [edit] = await store.edits_for_run(f"done:{id}")
    assert edit.status == "applied"


async def test_other_cut_off_buttons_are_reported(schedules, store, telegram, clock):
    later = clock.now + timedelta(hours=24)
    change = CellChange("E4", "2026-12-25", "2027-01-05")
    await store.save_pending(PendingEdit("p", PLANTS, "Plants", TAB, [change], later))
    await store.claim_pending("p", "approved", clock.now)
    await store.save_file_request(PendingFile("f", "Books", ["Title"], later))
    await store.claim_file_request("f", "approved", clock.now)
    clock.now += timedelta(minutes=6)
    await schedules.tick()
    await schedules.tick()
    texts = [text for text, _ in telegram.sent]
    assert len(texts) == 2
    [approve] = [t for t in texts if "Approve" in t]
    assert "Plants, Sheet1: E4" in approve and "No files were changed." in approve
    [create] = [t for t in texts if "Books" in t]
    assert "check the folder" in create


@pytest.mark.parametrize(
    ("since", "expected"),
    [
        (lambda google: google.events_by_id.clear(), "Review is gone from the calendar"),
        (lambda google: None, "Review was not deleted"),
        (lambda google: google.events_by_id["e"].update(etag="newer"), "check the calendar"),
        (lambda google: google.errors.append(TimeoutError("c1")), "check the calendar"),
    ],
)
async def test_a_cut_off_deletion_of_an_event_is_reported_once(
    schedules, store, telegram, clock, google, caplog, since, expected
):
    item = google.add("c1", "e", "2027-01-04", "2027-01-05", summary="Review")
    seen, later = version(from_google("c1", item), None), clock.now + timedelta(hours=24)
    request = PendingEvent("b", "delete", "this", "c1", "e", seen, "Review", {}, False, later)
    await store.save_event_request(request)
    await store.claim_event_request("b", "approved", clock.now)
    since(google)
    clock.now += timedelta(minutes=6)
    await schedules.tick()
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert "Delete for Review may not have finished" in text and expected in text
    assert expected in await store.take_note()
    assert "Review" not in caplog.text and "c1" not in caplog.text
    assert google.writes == []


async def test_checking_cut_off_buttons_has_one_time_limit(
    store, sheets, telegram, clock, google, monkeypatch
):
    """Each look can take several calls to Google, and there can be several buttons."""
    looked = []

    async def slow(calendars, calendar_id, event_id):
        looked.append(event_id)
        await asyncio.sleep(0.15)
        return None, None

    monkeypatch.setattr(Calendars, "find_with_series", slow)
    monkeypatch.setattr(Calendars, "find", lambda *_: slow(*_))
    calendars = Calendars(google, ["c1"], "bot@example.com", 15, WARSAW)
    limits = Limits(google_call=0.2)
    schedules = Schedules(store, sheets, telegram, clock, limits, zone=WARSAW, calendars=calendars)
    later = clock.now + timedelta(hours=24)
    for id in "abc":
        # A split, for which three events are read.
        request = PendingEvent(
            id, "change", "following", "c1", "e", "1", f"Yoga {id}", {"summary": "x"}, False,
            later, series_id="s", split="2027-01-04",
        )  # fmt: skip
        await store.save_event_request(request)
        await store.claim_event_request(id, "approved", clock.now)
    clock.now += timedelta(minutes=6)
    started = time_of_loop()
    await schedules.tick()
    assert time_of_loop() - started < 0.4
    assert looked
    assert len(telegram.sent) == 3
    for text, _ in telegram.sent:
        assert "I couldn't confirm whether Yoga" in text and "check the calendar" in text
    await schedules.tick()
    assert len(telegram.sent) == 3


def time_of_loop() -> float:
    return asyncio.get_running_loop().time()


async def test_cut_off_done_on_a_reminder_is_quiet(schedules, store, telegram, clock):
    await store.save_schedule(reminder(clock.now))
    await schedules.tick()
    await store.claim_notice(telegram.button("Done"), clock.now)
    clock.now += timedelta(minutes=6)
    await schedules.tick()
    assert len(telegram.sent) == 1 and await store.unfinished_claims(clock.now, 0) == []


# Stuck runs


async def test_stuck_run_is_reported(schedules, store, telegram, clock, caplog):
    started = clock.now
    await store.claim_run("tg-1", "chat", started)
    await store.set_step("tg-1", "change_cells")
    clock.now = started + timedelta(seconds=239)
    await schedules.tick()
    assert telegram.sent == [] and (await store.get_run("tg-1")).status == "running"

    clock.now = started + timedelta(seconds=240)
    with caplog.at_level(logging.INFO):
        await schedules.tick()
        await schedules.tick()
    assert (await store.get_run("tg-1")).status == "failed"
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "tg-1" in record.getMessage()
    [(text, _)] = telegram.sent
    assert "09:00" in text and "change_cells" in text


async def test_stuck_run_is_reported_in_the_same_tick(schedules, store, telegram, clock):
    await store.claim_run("tg-1", "chat", clock.now)
    clock.now += timedelta(minutes=5)
    clock.step = timedelta(seconds=1)
    await schedules.tick()
    assert len(telegram.sent) == 1


async def test_stuck_run_reports_its_edits(schedules, sheets, store, telegram, fake, clock):
    await store.claim_run("tg-1", "chat", clock.now)
    await sheets.change("tg-1", PLANTS, TAB, [CellChange("D4", "2026-12-18", "2026-12-25")])
    clock.now += timedelta(seconds=1)
    # The service died after this write reached the sheet but before it was logged.
    fake.put(PLANTS, TAB, "D5", "2026-12-25")
    cut_off = EditRecord(
        "e", "tg-1", "g", PLANTS, "Plants", TAB, "D5", "46356", "2026-12-25", None,
        "writing", clock.now,
    )  # fmt: skip
    await store.save_edit(cut_off)
    clock.now += timedelta(minutes=5)
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert "Saved: Plants, Sheet1: D4, D5" in text
    # So that Claude knows with the next message.
    assert "Saved: Plants, Sheet1: D4, D5" in await store.take_note()


async def test_stuck_run_is_failed_even_if_telegram_is_down(schedules, store, telegram, clock):
    await store.claim_run("tg-1", "chat", clock.now)
    telegram.error = TelegramError("sendMessage", "ConnectError")
    clock.now += timedelta(minutes=5)
    await schedules.tick()
    assert (await store.get_run("tg-1")).status == "failed"


async def test_stuck_run_report_is_sent_when_telegram_works_again(
    schedules, store, telegram, clock, caplog
):
    await store.claim_run("tg-1", "chat", clock.now)
    # The runner may have left an answer under the run's own ID.
    await store.save_reply(Reply("tg-1", "Watered.", clock.now, clock.now))
    telegram.error = TelegramError("sendMessage", "ConnectError")
    clock.now += timedelta(seconds=240)
    with caplog.at_level(logging.INFO):
        await schedules.tick()
        telegram.error = None
        for _ in range(3):
            clock.now += timedelta(minutes=2)
            await schedules.tick()
    texts = [text for text, _ in telegram.sent]
    assert len(texts) == 2 and any("Watered." in t for t in texts)
    assert sum("stopped without finishing" in t for t in texts) == 1
    assert (await store.take_note()).count("stopped without finishing") == 1
    assert len([r for r in caplog.records if "still running past" in r.getMessage()]) == 1


async def test_stuck_run_reports_its_other_actions(schedules, sheets, store, telegram, clock):
    await store.claim_run("tg-1", "chat", clock.now, "remind me to take pills")
    await store.record_action("tg-1", "Created the reminder Pills.")
    clock.now += timedelta(minutes=5)
    await schedules.tick()
    [(text, _)] = telegram.sent
    assert "Created the reminder Pills." in text and "No files were changed" not in text
    assert "remind me to take pills" in text
    assert "Created the reminder Pills." in await store.take_note()

    await store.claim_run("tg-2", "chat", clock.now)
    await sheets.change("tg-2", PLANTS, TAB, [CellChange("D4", "2026-12-18", "2026-12-25")])
    await store.record_action("tg-2", "Created the reminder Pills.")
    clock.now += timedelta(minutes=5)
    await schedules.tick()
    assert "Saved: Plants, Sheet1: D4" in telegram.sent[1][0]
    assert "Created the reminder Pills." in telegram.sent[1][0]


async def test_logs_have_no_content(schedules, store, telegram, clock, caplog):
    await store.save_schedule(watering(clock.now, tab="Private tab"))
    await store.save_schedule(reminder(clock.now))
    telegram.error = TelegramError("sendMessage", "ConnectError")
    with caplog.at_level(logging.DEBUG, logger="assistant"):
        await schedules.tick()
    assert caplog.records
    for secret in ("Private", "dentist", "Dentist", "Plant check"):
        assert secret not in caplog.text
