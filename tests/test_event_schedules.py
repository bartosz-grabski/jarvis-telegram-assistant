"""Event reminders over several ticks, with their buttons, on a fake Google Calendar."""

import asyncio
import logging
import selectors
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest

from assistant.calendars import CalendarClosed, Calendars, TryAgain
from assistant.event_links import Followers
from assistant.event_reminders import after_look, skip_passed
from assistant.events import from_google
from assistant.models import EventLink, Schedule
from assistant.schedules import HANDLED, LEASE_SECONDS, NotSaved, Schedules
from assistant.store import MemoryStore
from assistant.telegram import TelegramError
from tests.fakes import WARSAW, FakeCalendar, FakeTelegram, http_error

HOME = "home-id@example.com"
UNCHECKED = "I couldn't check whether the time is still right."
BUTTONS = ["Done", "Snooze"]


def at(text: str) -> datetime:
    """Local time, for example "01-04 14:00"."""
    return datetime.fromisoformat(f"2027-{text}").replace(tzinfo=WARSAW)


def google_times(start: str, end: str) -> dict[str, dict]:
    return {
        name: {"dateTime": at(time).isoformat(), "timeZone": "Europe/Warsaw"}
        for name, time in (("start", start), ("end", end))
    }


class Clock:
    now = at("01-04 09:00")

    def __call__(self) -> datetime:
        return self.now


class World:
    def __init__(self) -> None:
        async def no_wait(_: float) -> None:
            pass

        self.google, self.telegram, self.store = FakeCalendar(), FakeTelegram(), MemoryStore()
        self.clock = Clock()
        self.waited: list[float] = []
        self.while_waiting: Callable[[], Any] = lambda: None

        async def wait(seconds: float) -> None:
            self.waited.append(seconds)
            self.while_waiting()

        self.calendars = Calendars(
            self.google, [HOME], "bot@example.com", 15, WARSAW, sleep=no_wait,
            follow=Followers(self.store, WARSAW, self.clock, wait),
        )  # fmt: skip
        self.schedules = Schedules(
            self.store, None, self.telegram, self.clock, zone=WARSAW, calendars=self.calendars
        )

    # The calendar

    def dentist(self, start: str = "01-04 14:00", end: str = "01-04 15:00") -> None:
        self.google.add(
            HOME, "e", "2027-01-04", "2027-01-05", summary="Dentist", location="Main St"
        )
        self.google.events_by_id["e"] |= google_times(start, end)

    def yoga(self, rule: str = "FREQ=DAILY;COUNT=4") -> None:
        """At 14:00 from 4 January on."""
        recurrence = [f"RRULE:{rule}"]
        self.google.add(
            HOME, "s", "2027-01-04", "2027-01-05", summary="Yoga", recurrence=recurrence
        )
        self.google.events_by_id["s"] |= google_times("01-04 14:00", "01-04 15:00")

    def move(self, id: str, start: str, end: str) -> None:
        """An event, a whole series, or one occurrence by hand."""
        if id in self.google.events_by_id:
            event = self.google.events_by_id[id] | google_times(start, end)
            self.google._change_series(id, event)
        else:
            self.google.moved[id] = self.google._find(id) | google_times(start, end)

    # Reminders

    async def remind(
        self, id: str = "e", every: bool = False, minutes: int = 30, **times: Any
    ) -> Schedule:
        times = times or {"minutes_before": minutes}
        link = EventLink(HOME, "" if every else id, every=every, **times)
        event = from_google(HOME, self.google._find(id))
        events, series = [event], []
        if event.series_id or event.rule:
            whole = from_google(HOME, self.google._find(event.series_id or event.id))
            link = replace(
                link,
                series_id=whole.id,
                series_start=whole.start.isoformat(),
                series_zone=whole.zone,
                original_start=event.original_start,
            )
            series = [whole]
        if every:
            events = [from_google(HOME, e) for e in self.google._occurrences(series[0].id)]
            link = skip_passed(link, events, self.clock.now, WARSAW, series)
        step = after_look(link, events, self.clock.now, WARSAW, series)
        assert step.link and step.next_look and not step.texts
        schedule = Schedule(
            f"r-{id}", event.title, "event_reminder", step.next_look, event=step.link
        )
        await self.store.save_schedule(schedule)
        return schedule

    async def tick(self, time: str) -> list[str]:
        """What was sent at that time."""
        self.clock.now = at(time)
        before = len(self.telegram.sent)
        await self.schedules.tick()
        return self.telegram.texts[before:]

    async def until(self, time: str, minutes: int = 1) -> list[tuple[str, str]]:
        """Ticks up to and including that time. When something was sent, and what."""
        sent = []
        while self.clock.now < at(time):
            later = self.clock.now.astimezone(UTC) + timedelta(minutes=minutes)
            self.clock.now = later.astimezone(WARSAW)
            now = f"{self.clock.now:%m-%d %H:%M}"
            sent += [(now, text) for text in await self.tick(now)]
        return sent

    async def snooze(self) -> str:
        return await self.schedules.snooze(self.notice())

    def notice(self) -> str:
        return self.telegram.button("Snooze").partition(":")[2]

    async def saved(self) -> list[str]:
        return [s.id for s in await self.store.schedules()]


@pytest.fixture
def world():
    return World()


# The tick


async def test_it_is_sent_at_its_time_with_buttons_and_a_note_for_claude(world):
    world.dentist()
    await world.remind()
    assert await world.until("01-04 13:40") == [
        ("01-04 13:30", "Reminder: Dentist at 14:00, Main St")
    ]
    [(_, buttons)] = world.telegram.sent
    assert [label for label, _ in buttons] == BUTTONS
    assert "Reminder: Dentist at 14:00, Main St" in await world.store.take_note()
    # It is watched until the event has started, and then ends without a word.
    assert await world.saved() == ["r-e"]
    assert await world.until("01-04 14:10") == [] and await world.saved() == []


async def test_it_looks_about_every_five_minutes_and_once_more_when_it_is_due(world):
    world.dentist()
    await world.remind()
    world.clock.now = at("01-04 13:12")
    await world.tick("01-04 13:12")
    world.google.calls.clear()
    await world.until("01-04 13:30")
    assert len(world.google.calls) == 4  # at 13:17, 13:22, 13:27 and 13:30


async def test_done_only_confirms(world):
    world.dentist()
    await world.remind()
    await world.tick("01-04 13:30")
    done = world.telegram.button("Done").partition(":")[2]
    assert await world.schedules.done(done, world.clock.now) == "Done."
    assert await world.schedules.done(done, world.clock.now) == HANDLED
    assert await world.saved() == ["r-e"]


async def test_it_follows_an_event_that_moves(world):
    world.dentist()
    await world.remind()
    await world.until("01-04 13:00", 5)
    world.move("e", "01-04 16:00", "01-04 17:00")
    assert await world.until("01-04 15:35") == [
        ("01-04 15:30", "Reminder: Dentist at 16:00, Main St")
    ]
    world.move("e", "01-04 15:50", "01-04 17:00")
    assert await world.until("01-04 16:00") == [
        ("01-04 15:40", "Reminder: Dentist at 15:50, Main St")
    ]


async def test_a_cancelled_event_is_said_once(world):
    world.dentist()
    await world.remind()
    del world.google.events_by_id["e"]
    [(_, text)] = await world.until("01-04 14:30")
    assert "can't find Dentist at 14:00" in text and "removed its reminder" in text
    assert world.telegram.sent[0][1] == [] and await world.saved() == []


async def test_one_event_of_a_series_that_moves_is_found_again(world):
    world.yoga()
    await world.remind("s_20270105T130000Z")
    world.move("s", "01-04 15:00", "01-04 16:00")
    assert await world.until("01-05 14:45", 5) == [("01-05 14:30", "Reminder: Yoga at 15:00")]


async def test_one_event_that_a_moved_series_no_longer_has_is_said_to_be_gone(world):
    world.yoga()
    await world.remind("s_20270107T130000Z")
    world.move("s", "01-04 15:00", "01-04 16:00")
    world.google.events_by_id["s"]["recurrence"] = ["RRULE:FREQ=DAILY;COUNT=2"]
    [(_, text)] = await world.until("01-05 12:00", 5)
    assert "can't find Yoga" in text and await world.saved() == []


async def test_every_occurrence_until_a_last_message(world):
    world.yoga("FREQ=DAILY;COUNT=2")
    await world.remind("s", every=True)
    sent = await world.until("01-05 14:30", 5)
    assert [when for when, _ in sent] == ["01-04 13:30", "01-05 13:30", "01-05 14:00"]
    assert sent[1][1] == "Reminder: Yoga at 14:00"
    assert sent[2][1].startswith("Yoga has no more events in this series, so I removed")
    assert world.telegram.sent[2][1] == [] and await world.saved() == []


async def test_an_end_that_is_explained_gets_no_second_message(world):
    world.yoga()
    await world.remind("s", every=True)
    del world.google.events_by_id["s"]
    [(_, text)] = await world.until("01-04 14:30", 5)
    assert "can't find any more events of Yoga" in text and await world.saved() == []


async def test_one_cancelled_occurrence_is_passed_over_in_silence(world):
    world.yoga()
    await world.remind("s", every=True)
    world.google.cancel("s_20270104T130000Z")
    assert await world.until("01-05 13:35", 5) == [("01-05 13:30", "Reminder: Yoga at 14:00")]


async def test_every_occurrence_of_a_series_that_moves(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await world.until("01-04 13:35", 5)
    world.move("s", "01-04 16:00", "01-04 17:00")
    assert await world.until("01-05 16:00", 5) == [
        ("01-04 15:30", "Reminder: Yoga at 16:00"),
        ("01-05 15:30", "Reminder: Yoga at 16:00"),
    ]


async def test_an_occurrence_moved_by_hand_after_it_was_announced(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await world.until("01-04 13:35", 5)
    world.move("s_20270104T130000Z", "01-20 18:00", "01-20 19:00")  # beyond the usual list
    await world.until("01-04 23:00", 5)
    assert world.telegram.texts == ["Reminder: Yoga at 14:00"]
    sent = await world.until("01-20 18:00", 30)
    assert ("01-20 17:30", "Reminder: Yoga at 18:00") in sent


# Failures


@pytest.mark.parametrize(
    "error",
    [
        http_error(503),
        http_error(403, "rateLimitExceeded"),
        http_error(403, "quotaExceeded"),
        TimeoutError(),
        ConnectionResetError(),
    ],
)
async def test_an_outage_is_not_taken_for_a_cancellation_or_a_closed_calendar(world, error, caplog):
    world.dentist()
    await world.remind()
    world.google._fail_on, world.google._error = "get", error
    [(when, text)] = await world.until("01-04 13:50")
    assert (when, text) == ("01-04 13:30", f"Reminder: Dentist at 14:00, Main St\n{UNCHECKED}")
    assert [label for label, _ in world.telegram.sent[0][1]] == BUTTONS
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    # Google answers again. Nothing is repeated, and a move is noticed.
    world.google._fail_on = ""
    assert await world.until("01-04 13:56") == []
    world.move("e", "01-04 15:00", "01-04 16:00")
    assert await world.until("01-04 14:40") == [
        ("01-04 14:30", "Reminder: Dentist at 15:00, Main St")
    ]


async def test_a_closed_calendar_pauses_and_comes_back(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    world.google.calendar_error[HOME] = 404
    [(when, text)] = await world.until("01-05 15:00", 5)
    assert when == "01-04 13:30" and UNCHECKED in text and "is paused" in text
    del world.google.calendar_error[HOME]
    assert await world.until("01-06 13:35", 5) == [
        ("01-05 15:30", "Yoga at 14:00 has already started, and I didn't remind you in time."),
        ("01-06 13:30", "Reminder: Yoga at 14:00"),
    ]


async def test_a_calendar_that_was_closed_for_a_year_comes_back(world):
    world.yoga("FREQ=DAILY")
    schedule = await world.remind("s", every=True)
    link = replace(schedule.event, looked_at=at("01-04 09:00") - timedelta(days=400))
    linked = await world.calendars.look(link, world.clock.now)
    assert linked.events


async def test_an_unexpected_error_is_worth_an_email(world, caplog):
    world.dentist()
    await world.remind()
    world.google._fail_on, world.google._error = "get", ValueError("Dentist at home-id")
    assert UNCHECKED in (await world.until("01-04 13:30", 5))[0][1]
    assert [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "Dentist" not in caplog.text and "home-id" not in caplog.text


async def test_without_telegram_the_next_tick_tries_again(world, caplog):
    world.dentist()
    before = await world.remind()
    before = replace(before, next_at=at("01-04 13:30"))
    await world.store.save_schedule(before)
    world.telegram.error = TelegramError("sendMessage", "ConnectError")
    assert await world.tick("01-04 13:30") == []
    assert await world.store.schedules() == [before]
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    await world.tick("01-04 13:35")
    assert caplog.records[-1].levelname == "ERROR"
    world.telegram.error = None
    assert await world.tick("01-04 13:36") == ["Reminder: Dentist at 14:00, Main St"]
    assert await world.tick("01-04 13:37") == []


async def test_a_second_text_that_fails_does_not_repeat_the_first(world, monkeypatch):
    world.yoga("FREQ=DAILY")
    schedule = await world.remind("s", every=True, minutes=1500)  # a day and an hour before
    link = replace(schedule.event, looked_at=at("01-03 09:00"), announced={})
    await world.store.save_schedule(replace(schedule, event=link, next_at=at("01-04 15:00")))
    send = world.telegram.send

    async def fail_once(text: str, buttons: Any = None) -> int:
        if "didn't remind" in text:
            monkeypatch.setattr(world.telegram, "send", send)
            raise TelegramError("sendMessage", "ConnectError")
        return await send(text, buttons)

    monkeypatch.setattr(world.telegram, "send", fail_once)
    texts = await world.tick("01-04 15:00") + await world.tick("01-04 15:03")
    assert len(texts) == 2 and texts[0].startswith("Reminder: Yoga on 2027-01-05")
    assert "Yoga at 14:00 has already started" in texts[1]


async def test_logs_hold_no_texts_or_ids(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.dentist()
    await world.remind()
    for error in (http_error(503), http_error(404), http_error(400), TimeoutError(HOME)):
        world.google.errors = [error] * 5
        await world.until(f"{world.clock.now + timedelta(minutes=6):%m-%d %H:%M}")
    world.telegram.error = TelegramError("sendMessage", "status 400", 400)
    await world.until("01-04 13:40", 5)
    for secret in ("Dentist", "Main St", HOME, "home-id"):
        assert secret not in caplog.text


# Many at once


class FastLoop(asyncio.SelectorEventLoop):
    """Its clock jumps to the next timer instead of waiting. Not for work in threads."""

    def __init__(self) -> None:
        super().__init__(_Jumps(self))
        self.skipped = 0.0

    def time(self) -> float:
        return self.skipped


class _Jumps(selectors.DefaultSelector):
    def __init__(self, loop: FastLoop) -> None:
        super().__init__()
        self._loop = loop

    def select(self, timeout: float | None = None) -> list:
        self._loop.skipped += timeout or 0
        return super().select(0)


@pytest.mark.parametrize(("seconds", "took"), [(2, 8), (1000, 30)])
def test_twenty_looks_at_once_stay_well_within_a_minute(seconds, took):
    """The second case is a Google that never answers. Each look then ends after 15 seconds."""

    async def tick_with_twenty() -> tuple[int, float, list[str]]:
        world = World()
        running = most = 0

        async def look(link: EventLink, now: datetime) -> Any:
            nonlocal running, most
            running += 1
            most = max(most, running)
            try:
                await asyncio.sleep(seconds)
                raise CalendarClosed("closed")
            finally:
                running -= 1

        world.calendars.look = look
        world.dentist()
        schedule = await world.remind()
        for number in range(20):
            await world.store.save_schedule(replace(schedule, id=f"r{number}"))
        await world.store.delete_schedule("r-e")
        started = asyncio.get_running_loop().time()
        texts = await world.tick("01-04 13:30")
        return most, asyncio.get_running_loop().time() - started, texts

    with asyncio.Runner(loop_factory=FastLoop) as runner:
        most, elapsed, texts = runner.run(tick_with_twenty())
    assert most == 5 and elapsed == pytest.approx(took, abs=0.5)
    assert len(texts) == 20 and all(UNCHECKED in text for text in texts)


# Races


async def test_one_cancelled_during_the_look_is_neither_sent_nor_brought_back(world):
    world.dentist()
    await world.remind()
    world.google.after["get"] = [lambda: world.store._docs["schedules"].clear()]
    assert await world.tick("01-04 13:30") == [] and await world.saved() == []


async def test_one_cancelled_while_it_is_sent_is_not_brought_back(world, monkeypatch):
    world.dentist()
    await world.remind()
    send = world.telegram.send

    async def send_then_cancel(*args: Any) -> int:
        await world.store.delete_schedule("r-e")
        return await send(*args)

    monkeypatch.setattr(world.telegram, "send", send_then_cancel)
    assert len(await world.tick("01-04 13:30")) == 1 and await world.saved() == []


async def test_a_change_by_the_owner_during_a_tick_is_kept(world, monkeypatch):
    world.dentist()
    before = await world.remind()
    send = world.telegram.send
    link = replace(before.event, minutes_before=10, remind_at=at("01-04 13:50"))

    async def change_then_send(*args: Any) -> int:
        [read] = await world.store.schedules()
        await world.store.update_schedule("r-e", title="Teeth")
        assert await world.store.move_schedule(
            "r-e", read.next_at, at("01-04 13:35"), event=link, read=read.event
        )
        return await send(*args)

    monkeypatch.setattr(world.telegram, "send", change_then_send)
    await world.tick("01-04 13:30")
    [kept] = await world.store.schedules()
    assert (kept.title, kept.event, kept.next_at) == ("Teeth", link, at("01-04 13:35"))


# Snooze


async def test_snooze_waits_an_hour_and_reads_the_event_again(world):
    world.dentist()
    await world.remind(minutes=180)
    await world.until("01-04 11:01")
    assert "2027-01-04 12:01" in await world.snooze()
    assert await world.snooze() == HANDLED  # Telegram can deliver a tap again.
    world.google.events_by_id["e"]["location"] = "Side St"
    assert await world.until("01-04 13:30") == [
        ("01-04 12:01", "Reminder: Dentist at 14:00, Side St")
    ]
    assert await world.saved() == ["r-e"]
    # Once more, from the snoozed one.
    assert "2027-01-04 14:00" in await world.snooze()
    assert [text for _, text in await world.until("01-04 14:20")] == [
        "Reminder: Dentist at 14:00, Side St"
    ]
    assert await world.saved() == []


async def test_snooze_ends_when_the_event_starts(world):
    world.dentist()
    await world.remind()
    await world.until("01-04 13:31")
    assert "2027-01-04 14:00" in await world.snooze()
    assert await world.until("01-04 14:10") == [
        ("01-04 14:00", "Reminder: Dentist at 14:00, Main St")
    ]


async def test_snooze_of_an_all_day_event_during_its_day(world):
    world.google.add(HOME, "e", "2027-01-04", "2027-01-05", summary="Fair")
    await world.remind(days_before=0, at=time(10))
    await world.until("01-04 10:00", 5)
    assert "2027-01-04 11:00" in await world.snooze()
    assert await world.until("01-04 12:00", 5) == [("01-04 11:00", "Reminder: Fair on 2027-01-04")]


async def test_snooze_of_a_cancelled_or_started_event_says_so(world):
    world.dentist()
    await world.remind()
    await world.tick("01-04 13:30")
    world.clock.now = at("01-04 14:01")
    assert "Dentist at 14:00 has already started" in await world.snooze()
    assert await world.snooze() == HANDLED

    world.dentist("01-04 18:00", "01-04 19:00")
    await world.remind()
    await world.tick("01-04 17:30")
    del world.google.events_by_id["e"]
    assert "can't find Dentist at 18:00" in await world.snooze()
    assert await world.snooze() == HANDLED
    assert not [id for id in await world.saved() if id.startswith("snooze")]


async def test_snooze_after_a_move_leaves_it_to_the_original(world):
    world.dentist()
    await world.remind()
    await world.tick("01-04 13:30")
    world.move("e", "01-04 16:00", "01-04 17:00")
    said = await world.snooze()
    assert "Dentist at 16:00" in said and "again" in said
    assert await world.until("01-04 16:30") == [
        ("01-04 15:30", "Reminder: Dentist at 16:00, Main St")
    ]


async def test_snooze_on_an_older_message_after_the_new_time_was_sent(world):
    world.dentist()
    await world.remind(minutes=120)
    await world.until("01-04 12:00", 5)
    older = world.notice()
    world.move("e", "01-04 14:30", "01-04 15:00")
    await world.until("01-04 12:35", 5)
    assert world.telegram.texts[-1] == "Reminder: Dentist at 14:30, Main St"
    assert "2027-01-04 13:35" in await world.schedules.snooze(older)
    assert await world.until("01-04 14:35", 5) == [
        ("01-04 13:35", "Reminder: Dentist at 14:30, Main St")
    ]


@pytest.mark.parametrize("every", [False, True])
async def test_an_all_day_series_that_moves_by_a_day(world, every):
    event = world.google.add(HOME, "s", "2027-01-08", "2027-01-09", summary="Fair")
    event["recurrence"] = ["RRULE:FREQ=WEEKLY;COUNT=2"]
    id = "s" if every else "s_20270115"
    await world.remind(id, every=every, days_before=1, at=time(18))
    moved = event | {"start": {"date": "2027-01-09"}, "end": {"date": "2027-01-10"}}
    world.google._change_series("s", moved)
    sent = await world.until("01-15 18:00", 60)
    assert sent[-1] == ("01-15 18:00", "Reminder: Fair on 2027-01-16")
    assert len(sent) == (2 if every else 1)
    assert "19:00" in await world.snooze()
    assert (await world.until("01-15 19:00", 60))[-1][1] == "Reminder: Fair on 2027-01-16"


async def test_a_clock_change_does_not_move_a_reminder(world):
    world.clock.now = at("03-26 09:00")
    event = world.google.add(HOME, "s", "2027-03-26", "2027-03-27", summary="Yoga")
    event |= {"recurrence": ["RRULE:FREQ=DAILY"]} | google_times("03-26 14:00", "03-26 15:00")
    await world.remind("s", every=True)
    assert [when for when, _ in await world.until("03-29 14:00", 30)] == [
        "03-26 13:30", "03-27 13:30", "03-28 13:30", "03-29 13:30",
    ]  # fmt: skip


@pytest.mark.parametrize("cancelled", [False, True])
async def test_an_event_that_moves_after_the_snooze(world, cancelled):
    world.dentist()
    await world.remind(minutes=120)
    await world.until("01-04 12:00", 5)
    await world.snooze()
    if cancelled:
        await world.store.delete_schedule("r-e")
    world.move("e", "01-04 18:00", "01-04 19:00")
    sent = await world.until("01-04 17:00", 5)
    # The original says the new time when it is due. Without it, the copy does, and not the old one.
    when = "01-04 13:00" if cancelled else "01-04 16:00"
    assert sent == [(when, "Reminder: Dentist at 18:00, Main St")]


async def test_an_event_cancelled_after_the_snooze_is_said_once(world):
    world.dentist()
    await world.remind(minutes=120)
    await world.until("01-04 12:00", 5)
    await world.snooze()
    del world.google.events_by_id["e"]
    [(_, text)] = await world.until("01-04 14:30", 5)
    assert "can't find Dentist" in text and await world.saved() == []


async def test_a_snoozed_occurrence_of_every_one_is_a_reminder_of_its_own(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, minutes=120)
    await world.until("01-04 12:00", 5)
    await world.snooze()
    copy = next(s for s in await world.store.schedules() if s.id.startswith("snooze"))
    assert not copy.event.every and copy.event.event_id == "s_20270104T130000Z"
    assert copy.event.announced == {} and copy.event.snooze_of == "r-s"
    assert await world.until("01-04 23:00", 5) == [("01-04 13:00", "Reminder: Yoga at 14:00")]
    assert await world.saved() == ["r-s"]


async def test_a_snoozed_occurrence_that_is_cancelled_is_said_although_the_series_goes_on(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, minutes=120)
    await world.until("01-04 12:00", 5)
    await world.snooze()
    world.google.cancel("s_20270104T130000Z")
    [(when, text)] = await world.until("01-04 23:00", 5)
    assert when == "01-04 13:00" and "can't find Yoga at 14:00" in text
    assert await world.saved() == ["r-s"]


async def test_a_reminder_that_could_not_be_checked_can_be_snoozed(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, minutes=120)
    world.google._fail_on = "get"
    await world.until("01-04 12:00", 5)
    assert "13:00" in await world.snooze()
    assert await world.until("01-04 13:05", 5) == [
        ("01-04 13:00", f"Reminder: Yoga at 14:00\n{UNCHECKED}")
    ]
    assert "14:00" in await world.snooze()
    world.google._fail_on = ""
    assert await world.until("01-04 14:05", 5) == [("01-04 14:00", "Reminder: Yoga at 14:00")]


async def test_snooze_of_an_event_that_may_have_moved_can_be_tried_again(world):
    world.dentist()
    await world.remind()
    await world.tick("01-04 13:30")
    world.clock.now = at("01-04 14:01")
    world.google._fail_on = "get"
    with pytest.raises(NotSaved, match="again"):
        await world.snooze()
    world.google._fail_on = ""
    assert "already started" in await world.snooze()


async def test_a_snoozed_one_waits_for_telegram(world):
    world.dentist()
    await world.remind()
    await world.until("01-04 13:30", 5)
    await world.snooze()
    world.telegram.error = TelegramError("sendMessage", "ConnectError")
    assert await world.tick("01-04 14:00") == []
    world.telegram.error = None
    assert await world.tick("01-04 14:01") == ["Reminder: Dentist at 14:00, Main St"]


async def test_a_schedule_id_does_not_move_the_next_look(world):
    world.dentist()
    before = await world.remind()
    assert await world.schedules.snooze("r-e") == HANDLED
    assert await world.store.schedules() == [before]


# A split by Jarvis


async def split(world: World, id: str, start: str = "", key: str = "k") -> str:
    """This and the following events, an hour later, as Jarvis saves it."""
    event, series = await world.calendars.find_with_series(HOME, id)
    first = event.start + timedelta(hours=1)
    times = google_times(f"{first:%m-%d %H:%M}", f"{first + timedelta(hours=1):%m-%d %H:%M}")
    body = {"summary": "Yoga", "recurrence": ["RRULE:FREQ=DAILY"]} | times
    saved, _ = await world.calendars.save_scope(event, series, "following", body, False, key)
    return saved


THIRD = "s_20270106T130000Z"


async def test_every_occurrence_goes_on_with_the_new_series(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    assert await split(world, THIRD) == "saved"
    assert await world.until("01-07 14:35", 5) == [
        ("01-04 13:30", "Reminder: Yoga at 14:00"),
        ("01-05 13:30", "Reminder: Yoga at 14:00"),
        ("01-06 14:30", "Reminder: Yoga at 15:00"),
        ("01-07 14:30", "Reminder: Yoga at 15:00"),
    ]


async def test_one_event_goes_on_in_the_new_series(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s_20270107T130000Z")
    await split(world, THIRD)
    assert await world.until("01-07 14:35", 5) == [("01-07 14:30", "Reminder: Yoga at 15:00")]


async def test_a_second_split_of_the_new_series_is_followed_too(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await split(world, THIRD)
    new = next(id for id in world.google.events_by_id if id != "s")
    await split(world, f"{new}_20270107T140000Z", key="k2")
    sent = await world.until("01-07 15:35", 5)
    assert [when for when, _ in sent][-2:] == ["01-06 14:30", "01-07 15:30"]


async def test_the_links_are_saved_before_the_new_series(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    seen = []
    world.google.before["insert"] = [
        lambda: seen.append(world.store._docs["schedules"]["r-s"]["event"]["split_off"])
    ]
    await split(world, THIRD)
    assert len(seen[0]) == 1


@pytest.mark.parametrize("ending", [http_error(400), None])
async def test_a_new_series_under_another_id_is_followed_also_if_the_old_one_stays(world, ending):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await split(world, THIRD)
    first = next(id for id in world.google.events_by_id if id != "s")
    # The owner deletes it and undoes the end of the old one. Then the same request comes again.
    del world.google.events_by_id[first]
    world.google.events_by_id["s"]["recurrence"] = ["RRULE:FREQ=DAILY"]
    world.google.old[first] = {"id": first, "status": "cancelled", "etag": "1"} | google_times(
        "01-06 15:00", "01-06 16:00"
    )
    insert = world.google.insert

    def refuse_the_first(**options: Any) -> Any:
        if options["body"]["id"] == first:
            world.google.before["insert"] = [http_error(409)]
        return insert(**options)

    world.google.insert = refuse_the_first
    world.google.before["patch"] = [ending] if ending else []
    assert await split(world, THIRD) == ("both" if ending else "saved")
    second = next(id for id in world.google.events_by_id if id != "s")
    [kept] = await world.store.schedules()
    assert second != first and second in kept.event.split_off
    sent = await world.until("01-06 14:35", 5)
    assert ("01-06 14:30", "Reminder: Yoga at 15:00") in sent


async def test_without_the_links_there_is_no_split(world, monkeypatch, caplog):
    world.yoga("FREQ=DAILY")
    before = await world.remind("s", every=True)

    async def fail(*args: Any, **options: Any) -> bool:
        raise ConnectionError(HOME)

    monkeypatch.setattr(world.store, "move_schedule", fail)
    with pytest.raises(Exception, match="Nothing was changed"):
        await split(world, THIRD)
    assert world.google.writes == [] and await world.store.schedules() == [before]
    assert HOME not in caplog.text


async def test_a_split_waits_for_a_tick_that_is_sending(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    world.clock.now = at("01-04 13:30")
    [leased] = await world.store.lease_due(world.clock.now, 120)

    def end() -> None:
        if len(world.waited) == 3:
            world.store._docs["schedules"]["r-s"]["lease_until"] = None

    world.while_waiting = end
    await split(world, THIRD)
    assert len(world.waited) == 3
    [kept] = await world.store.schedules()
    assert len(kept.event.split_off) == 1


async def test_the_wait_for_a_tick_that_never_ends_is_bounded(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    world.clock.now = at("01-04 13:30")
    [leased] = await world.store.lease_due(world.clock.now, 120)
    with pytest.raises(TryAgain, match="Nothing was changed"):
        await split(world, THIRD)
    assert sum(world.waited) <= 30
    assert world.google.writes == [] and await world.store.schedules() == [leased]
    # What that tick then saves is kept, so it doesn't send its reminder again.
    assert await world.store.move_schedule(
        "r-s", leased.next_at, at("01-04 13:35"), event=leased.event, read=leased.event
    )
    assert await split(world, THIRD) == "saved"


async def test_a_tick_that_starts_just_before_the_split_is_saved_sends_once(world, monkeypatch):
    """After the check that no tick is at work, and with the message already on its way."""
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await world.until("01-04 13:29")
    move, send = world.store.move_schedule, world.telegram.send
    sending, sent = asyncio.Event(), asyncio.Event()
    ticks = []

    async def slow(*args: Any) -> int:
        sending.set()
        await sent.wait()
        return await send(*args)

    async def tick_first(*args: Any, **options: Any) -> bool:
        monkeypatch.setattr(world.store, "move_schedule", move)
        ticks.append(asyncio.create_task(world.tick("01-04 13:30")))
        await sending.wait()
        return await move(*args, **options)

    async def finish(_: float) -> None:
        sent.set()
        await ticks[0]

    monkeypatch.setattr(world.telegram, "send", slow)
    monkeypatch.setattr(world.store, "move_schedule", tick_first)
    monkeypatch.setattr(world.calendars._follow, "_sleep", finish)
    assert await split(world, THIRD) == "saved"
    sent.set()
    await ticks[0]
    assert [when for when, _ in await world.until("01-06 14:35", 5)] == [
        "01-05 13:30", "01-06 14:30",
    ]  # fmt: skip
    assert len(world.telegram.texts) == 3


async def test_a_split_during_a_look_is_seen_by_the_next_tick(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await world.until("01-04 13:29")

    def follow() -> None:
        doc = world.store._docs["schedules"]["r-s"]
        doc["event"]["split_off"] = {"n": "2027-01-06T14:00:00"}
        doc["lease_until"] = None

    world.google.after["instances"] = [follow]
    assert await world.tick("01-04 13:30") == []
    assert await world.tick("01-04 13:31") == ["Reminder: Yoga at 14:00"]
    [kept] = await world.store.schedules()
    assert kept.event.split_off == {"n": "2027-01-06T14:00:00"}


async def test_only_links_to_that_series_are_saved(world):
    world.yoga("FREQ=DAILY")
    world.dentist("01-10 14:00", "01-10 15:00")
    other = await world.remind()
    await split(world, THIRD)
    assert await world.store.schedules() == [other]


# Snooze and splits

T1, T4 = "s_20270104T130000Z", "s_20270107T130000Z"
AT_15 = "Reminder: Yoga at 15:00"


async def yoga_was_sent(world: World, every: bool) -> str:
    world.yoga("FREQ=DAILY")
    await world.remind("s" if every else T1, every=every)
    assert await world.until("01-04 13:31") == [("01-04 13:30", "Reminder: Yoga at 14:00")]
    return world.notice()


@pytest.mark.parametrize("every", [False, True])
@pytest.mark.parametrize("later", ["01-04 13:31", "01-04 13:40"])
async def test_snooze_on_a_message_from_before_a_split(world, every, later):
    notice = await yoga_was_sent(world, every)
    await split(world, T1)
    assert await world.until(later) == []
    said = await world.schedules.snooze(notice)
    assert "It has moved: Yoga at 15:00" in said
    assert await world.until("01-04 15:10") == [("01-04 14:30", AT_15)]


@pytest.mark.parametrize("every", [False, True])
async def test_snooze_after_a_split_without_the_original(world, every):
    notice = await yoga_was_sent(world, every)
    await world.store.delete_schedule("r-s" if every else f"r-{T1}")
    await split(world, T1)
    assert "2027-01-04 14:31" in await world.schedules.snooze(notice)
    assert await world.until("01-04 15:10") == [("01-04 14:31", AT_15)]


@pytest.mark.parametrize("every", [False, True])
@pytest.mark.parametrize("original", [False, True])
async def test_snooze_after_a_split_while_google_is_down(world, every, original):
    notice = await yoga_was_sent(world, every)
    if not original:
        await world.store.delete_schedule("r-s" if every else f"r-{T1}")
    await split(world, T1)
    world.google._fail_on = "get"
    assert "2027-01-04 14:00" in await world.schedules.snooze(notice)
    world.google._fail_on = ""
    when = "01-04 14:30" if original else "01-04 14:00"
    assert await world.until("01-04 15:10") == [(when, AT_15)]
    assert not [id for id in await world.saved() if id.startswith("snooze")]


@pytest.mark.parametrize("every", [False, True])
async def test_the_original_says_the_new_time_just_before_the_copy_is_due(world, every):
    world.yoga("FREQ=DAILY")
    await world.remind("s" if every else T1, every=every, minutes=120)
    await world.until("01-04 12:01")
    await split(world, T1)
    world.google._fail_on = "get"
    assert "2027-01-04 13:01" in await world.snooze()
    world.google._fail_on = ""
    assert await world.until("01-04 15:10") == [("01-04 13:00", AT_15)]


@pytest.mark.parametrize("every", [False, True])
@pytest.mark.parametrize("original", [False, True])
@pytest.mark.parametrize("down", [False, True])
async def test_snooze_after_two_splits(world, every, original, down):
    world.yoga("FREQ=DAILY")
    id = "s" if every else T4
    await world.remind(id, every=every, minutes=26 * 60)
    await world.until("01-06 12:01", 5)
    notice = world.notice()
    if not original:
        await world.store.delete_schedule(f"r-{id}")
    await split(world, THIRD)
    new = next(id for id in world.google.events_by_id if id != "s")
    await split(world, f"{new}_20270107T140000Z", key="k2")
    world.google._fail_on = "get" if down else ""
    said = await world.schedules.snooze(notice)
    world.google._fail_on = ""
    assert ("It has moved: Yoga on 2027-01-07 at 16:00" in said) == (original and not down)
    texts = [text for _, text in await world.until("01-07 16:10", 5)]
    about = [line for text in texts for line in text.splitlines() if "2027-01-07" in line]
    assert about == ["Reminder: Yoga on 2027-01-07 at 16:00"]


async def test_snooze_on_one_of_an_old_series_that_goes_on_next_to_the_new_one(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    world.google.before["patch"] = [http_error(400)]
    assert await split(world, T1) == "both"
    assert (await world.until("01-04 13:31"))[-1][1] == "Reminder: Yoga at 14:00"
    assert "2027-01-04 14:00" in await world.snooze()
    assert await world.until("01-04 14:10") == [("01-04 14:00", "Reminder: Yoga at 14:00")]


async def test_a_message_between_the_links_and_the_split_itself(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await world.until("01-04 13:29")
    follow = world.calendars._follow

    async def follow_and_tick(*args: Any) -> None:
        await follow(*args)
        assert await world.tick("01-04 13:30") == ["Reminder: Yoga at 14:00"]

    world.calendars._follow = follow_and_tick
    assert await split(world, T1) == "saved"
    assert "It has moved: Yoga at 15:00" in await world.snooze()


@pytest.mark.parametrize("every", [False, True])
async def test_a_split_during_the_tap(world, every, monkeypatch):
    notice = await yoga_was_sent(world, every)
    look = world.calendars.look

    async def look_then_split(link: EventLink, now: datetime) -> Any:
        monkeypatch.setattr(world.calendars, "look", look)
        found = await look(link, now)
        await split(world, T1)
        return found

    monkeypatch.setattr(world.calendars, "look", look_then_split)
    assert "It has moved: Yoga at 15:00" in await world.schedules.snooze(notice)
    assert await world.until("01-04 15:10") == [("01-04 14:30", AT_15)]


async def test_a_split_just_before_the_message_is_sent(world, monkeypatch):
    """The tick took so long that its hold on the reminder ended, so the split didn't wait."""
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    await world.until("01-04 13:29")
    save = world.store.save_notice

    async def split_then_save(notice: Any) -> None:
        monkeypatch.setattr(world.store, "save_notice", save)
        world.clock.now += timedelta(seconds=LEASE_SECONDS)
        await split(world, T1)
        await save(notice)

    monkeypatch.setattr(world.store, "save_notice", split_then_save)
    assert await world.until("01-04 15:10") == [("01-04 14:30", AT_15)]


async def test_links_saved_at_the_last_try_are_enough(world, monkeypatch):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True)
    move, tries = world.store.move_schedule, []

    async def busy(*args: Any, **options: Any) -> bool:
        tries.append(1)
        return len(tries) == 5 and await move(*args, **options)

    monkeypatch.setattr(world.store, "move_schedule", busy)
    assert await split(world, THIRD) == "saved" and len(tries) == 5


# One message about several events

T2 = "s_20270105T130000Z"
AT_14, AT_18 = "Reminder: Yoga at 14:00", "Reminder: Yoga at 18:00"


async def two_were_sent(world: World) -> None:
    """Yoga on 5 January at 14:00, and the one of the 6th, moved by hand to the 5th at 18:00."""
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, days_before=0, at=time(8))
    world.move(THIRD, "01-05 18:00", "01-05 19:00")
    assert await world.until("01-05 08:00", 5) == [("01-05 08:00", f"{AT_14}\n{AT_18}")]


async def test_snooze_brings_back_every_event_of_the_message(world):
    await two_were_sent(world)
    assert await world.snooze() == "I'll remind you on 2027-01-05 09:00."
    assert await world.snooze() == HANDLED
    sent = await world.until("01-05 23:00", 5)
    assert sorted(sent) == [("01-05 09:00", AT_14), ("01-05 09:00", AT_18)]
    assert await world.saved() == ["r-s"]


async def test_each_of_several_snoozed_events_is_read_again(world):
    await two_were_sent(world)
    await world.snooze()
    world.google.cancel(T2)
    world.google.moved[THIRD]["location"] = "Side St"
    first, second = sorted(text for _, text in await world.until("01-05 23:00", 5))
    assert "can't find Yoga at 14:00" in first and second == f"{AT_18}, Side St"


async def test_one_of_several_snoozed_events_that_moves_is_left_to_the_original(world):
    await two_were_sent(world)
    await world.snooze()
    world.move(THIRD, "01-07 18:00", "01-07 19:00")
    assert await world.until("01-05 23:00", 5) == [("01-05 09:00", AT_14)]
    assert ("01-07 08:00", f"{AT_14}\n{AT_18}") in await world.until("01-07 08:00", 5)


async def test_snooze_says_what_happens_to_each_event(world):
    await two_were_sent(world)
    notice = world.notice()
    world.clock.now = at("01-05 13:30")
    world.google.cancel(THIRD)
    gone, later = sorted((await world.schedules.snooze(notice)).splitlines())
    assert "can't find Yoga at 18:00" in gone
    assert later == "Yoga at 14:00: I'll remind you on 2027-01-05 14:00."
    assert await world.saved() == ["r-s", f"snooze-{notice}"]


async def test_snooze_of_events_that_start_at_different_times(world):
    await two_were_sent(world)
    world.clock.now = at("01-05 13:30")
    assert (await world.snooze()).splitlines() == [
        "Yoga at 14:00: I'll remind you on 2027-01-05 14:00.",
        "Yoga at 18:00: I'll remind you on 2027-01-05 14:30.",
    ]
    assert await world.until("01-05 18:30", 5) == [("01-05 14:00", AT_14), ("01-05 14:30", AT_18)]


async def test_snooze_of_several_events_while_google_is_down(world):
    await two_were_sent(world)
    world.google._fail_on = "get"
    assert await world.snooze() == "I'll remind you on 2027-01-05 09:00."
    sent = await world.until("01-05 09:00", 5)
    assert sorted(text for _, text in sent) == [f"{AT_14}\n{UNCHECKED}", f"{AT_18}\n{UNCHECKED}"]


async def test_snooze_keeps_the_button_if_one_of_several_events_is_not_known(world):
    await two_were_sent(world)
    world.clock.now = at("01-05 14:01")
    world.google._fail_on = "get"
    with pytest.raises(NotSaved, match="again"):
        await world.snooze()
    assert await world.saved() == ["r-s"]
    world.google._fail_on = ""
    started, later = (await world.snooze()).splitlines()
    assert "Yoga at 14:00 has already started" in started and "Yoga at 18:00: I'll" in later


@pytest.mark.parametrize("snoozed", [False, True])
async def test_several_events_are_followed_into_a_new_series(world, snoozed):
    await two_were_sent(world)
    await world.store.delete_schedule("r-s")
    if snoozed:
        await world.snooze()
    await split(world, T2)
    if not snoozed:
        assert await world.snooze() == "I'll remind you on 2027-01-05 09:00."
    # The new series doesn't know that one of them was moved by hand.
    assert sorted(await world.until("01-05 23:00", 5)) == [
        ("01-05 09:00", AT_15),
        ("01-05 09:00", "Reminder: Yoga on 2027-01-06 at 15:00"),
    ]


async def test_events_that_the_message_named_with_one_line_come_back_as_one(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, days_before=0, at=time(8))
    world.move(THIRD, "01-05 14:00", "01-05 15:00")
    assert await world.until("01-05 08:00", 5) == [("01-05 08:00", AT_14)]
    await world.snooze()
    assert await world.until("01-05 23:00", 5) == [("01-05 09:00", AT_14)]


async def test_a_message_saved_with_only_the_first_event_still_works(world):
    """As before there was one for each."""
    await two_were_sent(world)
    notice = world.store._docs["notices"][world.notice()]
    notice["rows"] = notice["rows"][:1]
    assert notice["rows"][0].keys() == {
        "file_id", "tab", "name", "name_cell", "done_cell", "done_value",
    }  # fmt: skip
    await world.store.delete_schedule("r-s")
    await split(world, T2)
    assert await world.snooze() == "I'll remind you on 2027-01-05 09:00."
    assert await world.until("01-05 23:00", 5) == [("01-05 09:00", AT_15)]


# A snoozed copy and its original: one of them always says what happened, and only one


def last_first(world: World, first: str, how: str) -> None:
    """The original or the copy ends first: in the same tick, or a tick earlier."""
    if how == "tick":
        later = "original" if first == "copy" else "copy"
        for id, doc in world.store._docs["schedules"].items():
            if id.startswith("snooze") == (later == "copy"):
                doc["next_at"] = at("01-04 14:01").astimezone(UTC)
        return
    look = world.calendars.look

    async def slower(link: EventLink, now: datetime) -> Any:
        found = await look(link, now)
        if bool(link.snooze_of) != (first == "copy"):
            await asyncio.sleep(0.05)
        return found

    world.calendars.look = slower


@pytest.mark.parametrize("first", ["original", "copy"])
@pytest.mark.parametrize("how", ["look", "tick"])
@pytest.mark.parametrize("what", ["one", "of every", "every", "last of every"])
async def test_one_cancelled_in_its_last_minutes_is_said_once(world, first, how, what):
    if what == "one":
        world.dentist()
        await world.remind()
    else:
        world.yoga("FREQ=DAILY;COUNT=1" if what == "last of every" else "FREQ=DAILY")
        await world.remind("s", every=True)
    await world.until("01-04 13:31")
    assert "14:00" in await world.snooze()
    assert await world.until("01-04 13:57") == []
    if what == "of every":
        world.google.cancel(T1)
    else:
        del world.google.events_by_id["e" if what == "one" else "s"]
    last_first(world, first, how)
    [(when, text)] = await world.until("01-04 14:20")
    assert when <= "01-04 14:02"
    assert "can't find" in text or "no more events" in text
    assert await world.saved() == (["r-s"] if what == "of every" else [])


@pytest.mark.parametrize("first", ["original", "copy"])
@pytest.mark.parametrize("how", ["look", "tick"])
@pytest.mark.parametrize("every", [False, True])
@pytest.mark.parametrize("start", ["01-04 13:58", "01-04 18:00"])
async def test_one_moved_in_its_last_minutes_is_said_once(world, first, how, every, start):
    await yoga_was_sent(world, every)
    await world.snooze()
    await world.until("01-04 13:57")
    world.move(T1, start, "01-04 19:00")
    last_first(world, first, how)
    [(when, text)] = await world.until("01-04 19:10")
    if start == "01-04 18:00":
        assert (when, text) == ("01-04 17:30", "Reminder: Yoga at 18:00")
    else:
        assert "Yoga at 13:58 has already started" in text and when <= "01-04 14:01"
    assert not [id for id in await world.saved() if id.startswith("snooze")]


@pytest.mark.parametrize("every", [False, True])
@pytest.mark.parametrize("down", [False, True])
async def test_one_moved_and_then_cancelled_is_said_once(world, every, down):
    await yoga_was_sent(world, every)
    await world.snooze()
    await world.until("01-04 13:57")
    world.move(T1, "01-04 18:00", "01-04 19:00")
    # The copy sees the move before the original does.
    last_first(world, "copy", "tick")
    assert await world.until("01-04 14:00") == []
    if down:
        # Neither says the old time, which is known to be wrong.
        world.google._fail_on = "get"
        assert await world.until("01-04 15:00") == []
        world.google._fail_on = ""
    del world.google.moved[T1]
    world.google.cancel(T1)
    [(_, text)] = await world.until("01-04 19:10")
    assert "can't find Yoga at" in text
    assert not [id for id in await world.saved() if id.startswith("snooze")]


async def test_a_copy_is_sent_if_the_original_will_not_say_the_new_time(world):
    await yoga_was_sent(world, True)
    await world.snooze()
    world.move(T1, "01-04 18:00", "01-04 19:00")
    # As after a change of the reminder's time that has passed for this one.
    link = world.store._docs["schedules"]["r-s"]["event"]
    link["announced"] = {key: at("01-04 18:00") for key in link["announced"]}
    assert await world.until("01-04 19:10") == [("01-04 14:00", "Reminder: Yoga at 18:00")]


async def test_snooze_on_an_older_message_while_google_is_down(world):
    world.dentist()
    await world.remind(minutes=120)
    await world.until("01-04 12:00", 5)
    older = world.notice()
    world.move("e", "01-04 14:30", "01-04 15:00")
    await world.until("01-04 12:35", 5)
    world.google._fail_on = "get"
    assert "2027-01-04 13:35" in await world.schedules.snooze(older)
    world.google._fail_on = ""
    assert await world.until("01-04 14:35", 5) == [
        ("01-04 13:35", "Reminder: Dentist at 14:30, Main St")
    ]


# The longest lead


async def test_a_daily_series_cut_short_with_the_longest_lead(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, days_before=60, at=time(8))
    await world.until("01-08 09:00", 60)
    world.google.events_by_id["s"]["recurrence"] = ["RRULE:FREQ=DAILY;COUNT=5"]
    [schedule] = await world.store.schedules()
    world.google.calls.clear()
    linked = await world.calendars.look(schedule.event, world.clock.now)
    assert len(world.google.calls) <= 8
    assert [e.id for e in linked.events] == ["s_20270108T130000Z"]


async def test_one_moved_far_away_is_found_in_a_series_cut_short(world):
    world.yoga("FREQ=DAILY")
    await world.remind("s", every=True, days_before=60, at=time(8))
    await world.until("01-08 09:00", 60)
    world.google.events_by_id["s"]["recurrence"] = ["RRULE:FREQ=DAILY;COUNT=5"]
    world.move("s_20270107T130000Z", "12-20 14:00", "12-20 15:00")
    [schedule] = await world.store.schedules()
    linked = await world.calendars.look(schedule.event, world.clock.now)
    assert "s_20270107T130000Z" in [e.id for e in linked.events]


def endless(world: World) -> EventLink:
    """52 dates were announced for a daily series. Then none of them can be found in it."""
    world.yoga("FREQ=DAILY")
    whole = from_google(HOME, world.google._find("s"))
    days = [at("01-05 14:00") + timedelta(days=n) for n in range(52)]
    world.calendars._coming = nothing
    return EventLink(
        HOME, "", "s", every=True, days_before=60, at=time(8), series_zone=whole.zone,
        series_start=whole.start.isoformat(), looked_at=at("01-04 09:00"),
        announced={f"{day:%Y-%m-%dT%H:%M:%S}": day for day in days},
    )  # fmt: skip


async def nothing(*_: Any) -> list:
    return []


def test_many_single_lookups_of_an_endless_series_share_the_time():
    """After a change from every day to once a week, each date that is missing is looked up."""

    async def look() -> tuple[int, float]:
        world = World()
        link, looked_up = endless(world), []
        whole = from_google(HOME, world.google._find("s"))

        async def find(*_: Any) -> Any:
            return whole

        async def planned_for(*args: Any) -> list:
            looked_up.append(args)
            await asyncio.sleep(1)
            return []

        world.calendars.find, world.calendars._planned_for = find, planned_for
        started = asyncio.get_running_loop().time()
        await world.calendars.look(link, world.clock.now)
        return len(looked_up), asyncio.get_running_loop().time() - started

    with asyncio.Runner(loop_factory=FastLoop) as runner:
        looked_up, took = runner.run(look())
    assert looked_up == 52 and took <= 7


async def test_a_calendar_that_closes_during_many_lookups_counts_as_closed(world):
    link = endless(world)

    async def closed(*_: Any) -> list:
        raise CalendarClosed("closed")

    world.calendars._planned_for = closed
    with pytest.raises(CalendarClosed):
        await world.calendars.look(link, world.clock.now)
