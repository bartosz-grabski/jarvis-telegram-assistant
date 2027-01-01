from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.event_reminders import (
    LOOK_EVERY,
    PAUSED_LOOK,
    Step,
    after_look,
    expected_at,
    follow_split,
    remind_at,
    skip_passed,
    without_look,
)
from assistant.events import Event
from assistant.models import EventLink
from tests.fakes import WARSAW

UNCHECKED = "I couldn't check whether the time is still right."


def at(text: str) -> datetime:
    """Local time, for example "01-04 14:00"."""
    return datetime.fromisoformat(f"2027-{text}").replace(tzinfo=WARSAW)


def event(start: str = "01-04 14:00", planned: str = "", **fields: Any) -> Event:
    """With `planned`, one occurrence of a series. A start without a time lasts all day."""
    begins = at(start) if ":" in start else date.fromisoformat(f"2027-{start}")
    ends = begins + timedelta(hours=1) if ":" in start else begins
    if planned:
        fields = {"series_id": "s", "original_start": at(planned).isoformat()} | fields
    values = {"id": f"e_{planned}", "etag": "1", "title": "Dentist"} | fields
    return Event("YOUR_CALENDAR_ID", start=begins, end=ends, **values)


def one(**fields: Any) -> EventLink:
    return EventLink("YOUR_CALENDAR_ID", "e_", **({"minutes_before": 30} | fields))


def every(**fields: Any) -> EventLink:
    """Of a series that started on 4 January at 14:00."""
    times = {"minutes_before": 30, "looked_at": at("01-01 00:00")}
    fields = times | {"series_start": at("01-04 14:00").isoformat()} | fields
    return EventLink("YOUR_CALENDAR_ID", "", series_id="s", every=True, **fields)


def series(start: str = "01-04 14:00", id: str = "s") -> Event:
    return event(start, id=id)


def look(link: EventLink | None, events: list[Event], now: str, *present: Event) -> Step:
    """`present` is the series, if it isn't as in `every`."""
    assert link
    step = after_look(link, events, at(now), WARSAW, present or [series()])
    check(step, now)
    return step


def fail(link: EventLink | None, now: str, closed: bool = False) -> Step:
    assert link
    step = without_look(link, at(now), WARSAW, closed)
    check(step, now)
    return step


def check(step: Step, now: str) -> None:
    assert (step.link is None) == (step.next_look is None)
    assert step.next_look is None or step.next_look > at(now)
    assert not any("YOUR_CALENDAR_ID" in text for text in step.texts)


def stays_quiet(step: Step, now: str) -> bool:
    return step.texts == [] and step.next_look == at(now) + LOOK_EVERY


def ended(step: Step) -> bool:
    return step.link is None


# The table of the spec, for one event


def test_moved_before_the_reminder_was_sent():
    link = look(one(), [event()], "01-04 13:00").link
    step = look(link, [event("01-04 16:00")], "01-04 13:30")
    assert stays_quiet(step, "01-04 13:30")
    assert step.link.remind_at == at("01-04 15:30")
    assert look(step.link, [event("01-04 16:00")], "01-04 15:30").texts == [
        "Reminder: Dentist at 16:00"
    ]


def test_moved_later_after_the_reminder_was_sent():
    link = look(one(), [event()], "01-04 13:30").link
    moved = [event("01-04 15:00")]
    step = look(link, moved, "01-04 13:35")
    assert stays_quiet(step, "01-04 13:35")
    step = look(step.link, moved, "01-04 14:30")
    assert step.texts == ["Reminder: Dentist at 15:00"]
    # And back: 15:00 is what the owner was told last.
    assert look(step.link, [event("01-04 14:45")], "01-04 14:35").texts == [
        "Reminder: Dentist at 14:45"
    ]


def test_moved_earlier_after_the_reminder_was_sent():
    link = look(one(), [event()], "01-04 13:30").link
    step = look(link, [event("01-04 13:50")], "01-04 13:35")
    assert step.texts == ["Reminder: Dentist at 13:50"]
    assert step.next_look == at("01-04 13:40")


def test_moved_and_back_before_the_new_time_was_announced():
    link = look(one(), [event()], "01-04 13:30").link
    link = look(link, [event("01-04 16:00")], "01-04 13:35").link
    assert stays_quiet(look(link, [event()], "01-04 13:40"), "01-04 13:40")


def test_title_or_place_changed():
    link = look(one(), [event()], "01-04 13:00").link
    changed = event(title="Dr Ada", place="12 High Street")
    step = look(link, [changed], "01-04 13:30")
    assert step.texts == ["Reminder: Dr Ada at 14:00, 12 High Street"]
    assert (step.link.title, step.link.place) == ("Dr Ada", "12 High Street")
    # A new title alone doesn't send it again.
    assert stays_quiet(look(step.link, [event()], "01-04 13:35"), "01-04 13:35")


def test_moved_so_that_the_reminder_time_has_passed():
    link = look(one(), [event()], "01-04 10:00").link
    step = look(link, [event("01-04 10:20")], "01-04 10:05")
    assert step.texts == ["Reminder: Dentist at 10:20"]
    assert step.next_look == at("01-04 10:10")


@pytest.mark.parametrize("before", ["01-04 13:00", "01-04 13:30"])
@pytest.mark.parametrize("found", [[], [event(status="cancelled")]])
def test_cancelled_deleted_or_gone(before, found):
    link = look(one(), [event()], before).link
    step = look(link, found, "01-04 13:35")
    assert step.texts == [
        "I can't find Dentist at 14:00 any more. It was probably cancelled or deleted, "
        "so I removed its reminder."
    ]
    assert ended(step) and not step.sent


def test_gone_after_it_was_announced_and_started():
    link = look(one(), [event()], "01-04 13:30").link
    assert look(link, [], "01-04 14:02") == Step([], None, None)


def test_gone_after_its_time_passed_without_a_reminder():
    link = look(one(), [event()], "01-04 13:00").link
    step = look(link, [], "01-05 09:00")
    assert "Dentist on 2027-01-04 at 14:00" in step.texts[0] and ended(step)


def test_one_occurrence_of_a_series_cancelled():
    first, second = event("01-04 14:00", "01-04 14:00"), event("01-05 14:00", "01-05 14:00")
    link = look(every(), [first, second], "01-04 13:00").link
    step = look(link, [second], "01-04 13:30")
    assert stays_quiet(step, "01-04 13:30")
    assert step.link.starts_at == at("01-05 14:00")
    # Also after it was announced.
    link = look(link, [first, second], "01-04 13:30").link
    assert stays_quiet(look(link, [second], "01-04 13:35"), "01-04 13:35")


def test_in_the_past_and_never_sent():
    link = look(one(), [event()], "01-04 13:00").link
    step = look(link, [event()], "01-04 14:00")
    assert step.texts == [
        "Dentist at 14:00 has already started, and I didn't remind you in time. "
        "I removed its reminder."
    ]
    assert ended(step) and not step.sent
    # The same if it was moved there after a reminder for another time.
    link = look(one(), [event()], "01-04 13:30").link
    step = look(link, [event("01-04 13:32")], "01-04 13:35")
    assert "Dentist at 13:32 has already started" in step.texts[0] and ended(step)


def test_google_cant_be_reached():
    link = look(one(), [event(place="12 High Street")], "01-04 13:27").link
    step = fail(link, "01-04 13:29")
    assert step.texts == [] and step.next_look == at("01-04 13:30")
    step = fail(step.link, "01-04 13:30")
    assert step.texts == [f"Reminder: Dentist at 14:00, 12 High Street\n{UNCHECKED}"]
    assert step.sent == ("e_",)
    # Once, however long it takes.
    for now in ("01-04 13:35", "01-04 14:30", "01-06 09:00"):
        assert stays_quiet(again := fail(step.link, now), now)
        assert again.link == step.link
    # Then what really happened counts.
    assert look(step.link, [event()], "01-04 14:30") == Step([], None, None)
    assert look(step.link, [event("01-04 14:50")], "01-04 14:30").texts == [
        "Reminder: Dentist at 14:50"
    ]


def test_unreachable_after_a_start_that_was_missed_waits_for_the_facts():
    link = look(one(), [event()], "01-04 13:00").link
    step = fail(link, "01-04 15:00")
    assert stays_quiet(step, "01-04 15:00")
    assert "has already started" in look(step.link, [event()], "01-04 15:05").texts[0]


def test_calendar_no_longer_shared():
    coming = [event(f"01-0{day} 14:00", f"01-0{day} 14:00") for day in (4, 5)]
    link = look(every(), coming, "01-04 13:00").link
    step = fail(link, "01-04 13:05", closed=True)
    assert stays_quiet(step, "01-04 13:05") and not step.link.paused
    step = fail(step.link, "01-04 13:30", closed=True)
    [text] = step.texts
    assert text.startswith(f"Reminder: Dentist at 14:00\n{UNCHECKED}\n")
    assert "paused" in text and step.sent
    assert step.link.paused and step.next_look == at("01-04 13:30") + PAUSED_LOOK
    # Also if Google can't be reached meanwhile.
    for closed in (True, False):
        step = fail(step.link, "01-04 14:30", closed)
        assert step.texts == [] and step.next_look == at("01-04 15:30")
    step = look(step.link, coming, "01-04 15:30")
    assert stays_quiet(step, "01-04 15:30") and not step.link.paused
    assert look(step.link, coming, "01-05 13:30").texts == ["Reminder: Dentist at 14:00"]


@pytest.mark.parametrize(("sent", "now"), [("01-04 13:30", "13:35"), ("01-04 13:00", "14:10")])
def test_calendar_closes_when_there_is_nothing_left_to_send(sent, now):
    link = look(one(), [event()], sent).link
    step = fail(link, f"01-04 {now}", closed=True)
    assert step.texts == [
        "I can no longer open the calendar of Dentist at 14:00. "
        "Its reminder is paused until I can open it again."
    ]
    assert not step.sent
    assert fail(step.link, "01-04 13:59", closed=True).texts == []


def test_a_finished_event_isnt_kept_for_a_closed_calendar():
    link = look(one(), [event()], "01-04 13:30").link
    paused = fail(link, "01-04 13:35", closed=True).link
    for told in (link, paused):
        assert not ended(fail(told, "01-04 13:59", closed=True))
        assert fail(told, "01-04 14:00", closed=True) == Step([], None, None)
        assert not ended(fail(told, "01-04 14:00"))  # it may have moved
    unsent = look(one(), [event()], "01-04 13:00").link
    step = fail(unsent, "01-04 14:10", closed=True)
    assert len(step.texts) == 1 and not ended(fail(step.link, "01-04 16:00", closed=True))


# When


def test_next_look_is_the_reminder_or_5_minutes_from_now():
    assert look(one(), [event()], "01-04 13:27").next_look == at("01-04 13:30")
    assert look(one(), [event()], "01-04 13:20").next_look == at("01-04 13:25")


@pytest.mark.parametrize(
    ("times", "start", "expected"),
    [
        # The clocks go forward on 28 March and back on 31 October.
        ({"days_before": 1, "at": time(18)}, "03-28 14:00", "2027-03-27T17:00+00:00"),
        ({"days_before": 1, "at": time(18)}, "03-29 14:00", "2027-03-28T16:00+00:00"),
        ({"days_before": 1, "at": time(18)}, "10-31", "2027-10-30T16:00+00:00"),
        ({"days_before": 1, "at": time(2, 30)}, "03-29", "2027-03-28T01:30+00:00"),
        ({"minutes_before": 30}, "03-28 03:10", "2027-03-28T00:40+00:00"),
        ({"minutes_before": 120}, "10-31 03:30", "2027-10-31T00:30+00:00"),
        ({"minutes_before": 30}, "01-04", "2027-01-03T22:30+00:00"),
        ({"days_before": 0, "at": time(8)}, "01-04", "2027-01-04T07:00+00:00"),
        # Never later than the start.
        ({"days_before": 0, "at": time(18)}, "01-04 14:00", "2027-01-04T13:00+00:00"),
    ],
)
def test_remind_at(times, start, expected):
    link = EventLink("c", "e", **times)
    assert remind_at(link, event(start), WARSAW) == datetime.fromisoformat(expected)


def test_real_minutes_when_the_clocks_change():
    # From 01:30 it is an hour to 03:30, not two. `now` is in the same zone as the event.
    step = look(one(minutes_before=60), [event("03-28 03:30")], "03-28 01:29")
    assert step.texts == [] and step.next_look == at("03-28 01:30")
    assert look(step.link, [event("03-28 03:30")], "03-28 01:30").texts


def test_a_reminder_at_the_start_itself_is_sent():
    link = look(one(minutes_before=0), [event()], "01-04 13:58").link
    step = look(link, [event()], "01-04 14:01")
    assert step.texts == ["Reminder: Dentist at 14:00"]
    step = look(step.link, [event()], "01-04 14:03")
    assert step.texts == []


def test_an_all_day_event_is_reminded_of_on_the_day_itself():
    link = one(minutes_before=None, days_before=0, at=time(8))
    step = look(link, [event("01-04")], "01-04 07:58")
    assert step.next_look == at("01-04 08:00")
    step = look(step.link, [event("01-04")], "01-04 08:00")
    assert step.texts == ["Reminder: Dentist on 2027-01-04"]
    assert stays_quiet(look(step.link, [event("01-04")], "01-04 23:00"), "01-04 23:00")
    assert ended(look(step.link, [event("01-04")], "01-05 00:00"))


# What it says


@pytest.mark.parametrize(
    ("start", "now", "text"),
    [
        ("01-04 14:00", "01-04 08:00", "Reminder: Dentist at 14:00, 12 High Street"),
        ("01-04 14:00", "01-03 23:59", "Reminder: Dentist on 2027-01-04 at 14:00, 12 High Street"),
        ("01-04", "01-03 18:00", "Reminder: Dentist on 2027-01-04, 12 High Street"),
    ],
)
def test_text(start, now, text):
    link = one(minutes_before=60 * 24)
    step = look(link, [event(start, place="12 High Street")], now)
    assert (step.texts, step.sent) == ([text], ("e_",))


# Late and twice


def test_late_but_not_started_is_sent_once():
    link = look(one(), [event()], "01-04 09:00").link
    step = look(link, [event()], "01-04 13:59")
    assert step.texts == ["Reminder: Dentist at 14:00"]


def test_the_same_look_twice_announces_once():
    for link, found in [(one(), event()), (every(), event("01-04 14:00", "01-04 14:00"))]:
        step = look(link, [found], "01-04 13:30")
        assert len(step.texts) == 1
        assert look(step.link, [found], "01-04 13:30").texts == []


def test_the_given_link_is_not_changed():
    link = every()
    look(link, [event("01-04 14:00", "01-04 14:00")], "01-04 13:30")
    assert link == every()


# Every occurrence


def days(*numbers: int, hour: str = "14:00", **fields: Any) -> list[Event]:
    return [event(f"01-{n:02} {hour}", f"01-{n:02} {hour}", **fields) for n in numbers]


def test_announced_occurrences_are_watched_until_they_start():
    step = look(every(), days(4, 5), "01-04 13:30")
    assert step.sent == ("e_01-04 14:00",)
    assert list(step.link.announced.values()) == [at("01-04 14:00")]
    assert step.link.remind_at == at("01-05 13:30")
    # It is still going on, so the look finds it.
    step = look(step.link, days(4, 5), "01-04 14:00")
    assert step.texts == [] and step.link.announced == {}
    assert stays_quiet(look(step.link, days(4, 5), "01-04 14:05"), "01-04 14:05")


def test_an_announced_occurrence_that_moves_is_announced_again():
    link = look(every(), days(4, 5), "01-04 13:30").link
    moved = [event("01-04 16:00", "01-04 14:00"), *days(5)]
    step = look(link, moved, "01-04 13:35")
    assert step.texts == [] and step.link.remind_at == at("01-04 15:30")
    step = look(step.link, moved, "01-04 15:30")
    assert step.texts == ["Reminder: Dentist at 16:00"]
    assert len(step.link.announced) == 1


def test_the_last_occurrence_ends_the_schedule_silently():
    link = look(every(), days(4), "01-04 13:30").link
    link = look(link, days(4), "01-04 13:55").link
    assert look(link, days(4), "01-04 14:00") == Step([], None, None)
    assert look(link, [], "01-04 15:10") == Step([], None, None)


@pytest.mark.parametrize("now", ["01-04 13:00", "01-04 13:30"])
def test_a_whole_series_that_is_gone_is_said(now):
    link = look(every(), days(4, 5), now).link
    step = look(link, [], "01-04 13:35")
    assert step.texts == ["I can't find any more events of Dentist, so I removed its reminder."]
    assert ended(step)


def test_a_moved_series_is_announced_for_its_new_time_only():
    link = look(every(), days(4, 5), "01-04 13:30").link
    later, moved = days(4, 5, hour="15:00"), series("01-04 15:00")  # with new IDs
    step = look(link, later, "01-04 13:35", moved)
    assert step.texts == [] and step.link.remind_at == at("01-04 14:30")
    # Back again before that: 14:00 is still what the owner knows.
    assert look(step.link, days(4, 5), "01-04 13:40").texts == []
    step = look(step.link, later, "01-04 14:30", moved)
    assert step.texts == ["Reminder: Dentist at 15:00"]
    # Back again after that: now they know 15:00.
    step = look(step.link, days(4, 5, hour="14:40"), "01-04 14:35", series("01-04 14:40"))
    assert step.texts == ["Reminder: Dentist at 14:40"]
    step = look(step.link, later, "01-04 14:36", moved)
    assert step.texts == ["Reminder: Dentist at 15:00"]


def test_a_series_that_moves_away_and_back_repeats_nothing():
    two_days = every(minutes_before=2 * 24 * 60)
    link = look(two_days, days(4, 5, 6), "01-03 14:00").link
    assert len(link.announced) == 2
    later, moved = days(4, 5, 6, hour="13:00"), series("01-04 13:00")
    step = look(link, later, "01-03 13:30", moved)
    assert len(step.sent) == 2
    # The next one becomes due while the series is away.
    step = look(step.link, later, "01-04 12:30", moved)
    assert stays_quiet(step, "01-04 12:30")
    step = look(step.link, later, "01-04 13:00", moved)
    assert step.sent == ("e_01-06 13:00",)
    link = look(link, days(4, 5, 6, hour="16:00"), "01-03 14:05", series("01-04 16:00")).link
    # Only the 4th was announced for 16:00, so only for that one does 14:00 count as new.
    step = look(link, days(4, 5, 6), "01-03 14:10")
    assert step.texts == ["Reminder: Dentist on 2027-01-04 at 14:00"]


def test_a_series_moved_by_a_day_repeats_no_start_that_was_announced():
    link = look(every(minutes_before=2 * 24 * 60), days(4, 5, 6), "01-03 14:00").link
    moved = series("01-05 14:00")
    step = look(link, days(5, 6, 7), "01-04 09:00", moved)
    assert step.texts == []
    step = look(step.link, days(5, 6, 7), "01-04 14:00", moved)
    assert step.texts == ["Reminder: Dentist on 2027-01-06 at 14:00"]
    assert look(step.link, days(5, 6, 7), "01-04 14:05", moved).texts == []


def test_a_series_moved_across_a_clock_change_keeps_its_occurrences():
    planned = ["03-27 14:00", "03-28 14:00", "03-29 14:00"]
    link = every(series_start=at("03-27 14:00").isoformat(), minutes_before=2 * 24 * 60)
    step = look(link, [event(p, p) for p in planned], "03-26 14:00", series("03-27 14:00"))
    known = set(step.link.announced)
    # The first one now starts after the change, two days of 23 and 24 hours later.
    later = [event(p, p) for p in ("03-28 15:00", "03-29 15:00", "03-30 15:00")]
    step = look(step.link, later, "03-27 15:00", series("03-28 15:00"))
    assert step.sent == ("e_03-28 15:00", "e_03-29 15:00")
    assert set(step.link.announced) == known


def test_an_occurrence_in_the_hour_that_the_clocks_skip_stays_the_same_one():
    # On 28 March there is no 02:30, so that day's event is at 03:30.
    link = every(series_start=at("03-27 02:30").isoformat(), minutes_before=24 * 60)
    half_past_two = [event("03-28 03:30", "03-28 03:30")]
    half_past_one = [event("03-28 01:30", "03-28 01:30")]
    link = look(link, half_past_two, "03-27 03:30", series("03-27 02:30")).link
    known = set(link.announced)
    assert expected_at(link, [series("03-27 02:30")], WARSAW) == [("s", at("03-28 03:30"))]
    step = look(link, half_past_one, "03-27 04:00", series("03-27 01:30"))
    assert step.sent and set(step.link.announced) == known
    # Back again, after the other time was announced.
    step = look(step.link, half_past_two, "03-27 04:05", series("03-27 02:30"))
    assert step.texts == ["Reminder: Dentist on 2027-03-28 at 03:30"]


@pytest.mark.parametrize("sent", [True, False])
def test_a_series_that_moves_into_the_past_is_said(sent):
    link = look(every(), days(4, 5), "01-04 13:30" if sent else "01-04 13:00").link
    hour, now = ("13:00", "01-04 13:35") if sent else ("12:30", "01-04 13:05")
    moved = series(f"01-04 {hour}")
    step = look(link, days(4, 5, hour=hour), now, moved)
    assert step.texts == [
        f"Dentist at {hour} has already started, and I didn't remind you in time."
    ]
    assert not step.sent
    assert look(step.link, days(4, 5, hour=hour), "01-04 13:40", moved).texts == []


@pytest.mark.parametrize("sent", [True, False])
def test_an_occurrence_moved_by_hand_to_a_time_that_is_over_is_said(sent):
    link = look(every(), days(4, 5), "01-04 13:30" if sent else "01-04 13:00").link
    events = [event("01-04 10:00", "01-04 14:00"), *days(5)]
    # The caller finds it where the link says to look.
    assert ("s", at("01-04 14:00")) in expected_at(link, [series()], WARSAW)
    step = look(link, events, "01-04 13:35")
    assert step.texts == ["Dentist at 10:00 has already started, and I didn't remind you in time."]
    assert look(step.link, events, "01-04 13:40").texts == []


def test_an_occurrence_cancelled_and_restored_is_announced_once():
    link = look(every(minutes_before=2 * 24 * 60), days(4, 5, 6), "01-02 14:00").link
    link = look(link, days(5, 6), "01-02 15:00").link
    step = look(link, days(5, 6), "01-03 14:00")
    assert step.sent == ("e_01-05 14:00",)
    assert look(step.link, days(4, 5, 6), "01-03 15:00").texts == []


def test_occurrences_that_take_over_each_others_starts_repeat_nothing():
    link = every(minutes_before=24 * 60, looked_at=at("01-05 13:55"))
    link = look(link, days(5, 6, 7, 8), "01-05 13:55").link
    link = look(link, days(5, 6, 7, 8), "01-05 14:00").link  # announced: the 6th
    moved = [event("01-06 14:00", "01-08 14:00"), event("01-06 13:00", "01-06 14:00"), *days(7)]
    step = look(link, moved, "01-05 14:05")
    assert step.texts == ["Reminder: Dentist on 2027-01-06 at 13:00"]
    # The 8th now holds 14:00. It moves, and the 7th comes to 13:00 and the 6th to 14:00.
    moved = [
        event("01-06 12:00", "01-08 14:00"),
        event("01-06 14:00", "01-06 14:00"),
        event("01-06 13:00", "01-07 14:00"),
    ]
    step = look(step.link, moved, "01-05 14:10")
    assert step.texts == ["Reminder: Dentist on 2027-01-06 at 12:00"]
    assert look(step.link, moved, "01-05 14:15").texts == []


@pytest.mark.parametrize("link", [one(), every()])
def test_moved_back_to_an_announced_time_that_is_over(link):
    def moved(start: str) -> list[Event]:
        return [event(start, "01-04 14:00" if link.every else "")]

    link = look(link, moved("01-04 14:00"), "01-04 13:30").link
    link = look(link, moved("01-05 14:00"), "01-04 13:35").link
    # It is there, and the owner was reminded of that time.
    assert look(link, moved("01-04 14:00"), "01-05 09:00") == Step([], None, None)


def test_an_occurrence_moved_by_hand_in_a_series_that_moves():
    alone = [event("01-04 15:00", "01-04 14:00"), *days(5)]
    link = look(every(), alone, "01-04 14:30").link
    # Google gives it the time of the series again, which here is the one announced.
    later, moved = days(4, 5, hour="15:00"), series("01-04 15:00")
    step = look(link, later, "01-04 14:35", moved)
    assert stays_quiet(step, "01-04 14:35")
    # Another time is announced.
    step = look(step.link, days(4, 5, hour="14:50"), "01-04 14:40", series("01-04 14:50"))
    assert step.texts == ["Reminder: Dentist at 14:50"]


@pytest.mark.parametrize("hour", ["14:00", "16:00"])
def test_a_split_carries_on_with_the_new_series(hour):
    two_days = every(minutes_before=2 * 24 * 60)
    link = look(two_days, days(4, 5, 6), "01-03 14:00").link  # 4 and 5 are announced
    link = follow_split(link, days(5)[0], "new", WARSAW, [series()])
    new = [event(f"01-0{n} {hour}", f"01-0{n} {hour}", series_id="new") for n in (5, 6)]
    present = [series(), series(f"01-05 {hour}", "new")]
    step = look(link, [*days(4), *new], "01-03 16:30", *present)
    again = ["Reminder: Dentist on 2027-01-05 at 16:00"] if hour == "16:00" else []
    assert step.texts == again
    assert set(expected_at(step.link, present, WARSAW)) == {
        ("s", at("01-04 14:00")),
        ("new", at(f"01-05 {hour}")),
        ("new", at(f"01-06 {hour}")),
    }
    # Its first half ends without a word, and the new series goes on.
    step = look(step.link, new, "01-04 17:00", *present)
    assert step.sent == ("e_01-06 " + hour,)


def in_zone(
    zone: str, first: str, *planned: str, moved: dict[str, str] | None = None, id: str = "s"
) -> tuple[Event, list[Event]]:
    """A series and occurrences of it, all by the clock of its own zone."""

    def moment(text: str) -> datetime:
        return datetime.fromisoformat(f"2027-{text}").replace(tzinfo=ZoneInfo(zone))

    def made(text: str, **fields: Any) -> Event:
        start = moment((moved or {}).get(text, text))
        end = start + timedelta(hours=1)
        return Event("c", etag="1", title="Dentist", start=start, end=end, zone=zone, **fields)

    occurrences = [
        made(p, id=f"{id}_{p}", series_id=id, original_start=moment(p).isoformat()) for p in planned
    ]
    return made(first, id=id), occurrences


def of(present: Event, **fields: Any) -> EventLink:
    fields = {"looked_at": at("03-20 00:00")} | fields
    start = present.start.isoformat()
    return every(series_start=start, series_zone=present.zone, **fields)


@pytest.mark.parametrize("zone", ["UTC", "Europe/Warsaw"])
def test_a_series_in_another_zone_moves_across_a_clock_change_and_back(zone):
    saturday, saturdays = in_zone(zone, "01-02 14:00", "03-27 14:00", "04-03 14:00")
    sunday, sundays = in_zone(zone, "01-03 14:00", "03-28 14:00", "04-04 14:00")
    link = look(of(saturday, minutes_before=2 * 24 * 60), saturdays, "03-25 15:00", saturday).link
    assert len(link.announced) == 1
    link = look(link, sundays, "03-25 18:00", sunday).link
    step = look(link, sundays, "03-26 16:00", sunday)
    assert step.sent == ("s_03-28 14:00",)
    # The owner knows Sunday, so Saturday must be said again.
    step = look(step.link, saturdays, "03-26 18:00", saturday)
    assert step.sent == ("s_03-27 14:00",)


@pytest.mark.parametrize("zone", ["UTC", "Europe/Warsaw"])
def test_a_series_in_another_zone_moves_into_the_past_across_a_clock_change(zone):
    sunday, sundays = in_zone(zone, "01-03 14:00", "03-28 14:00", "04-04 14:00")
    saturday, saturdays = in_zone(zone, "01-02 14:00", "03-27 14:00", "04-03 14:00")
    link = look(of(sunday), sundays, "03-28 12:00", sunday).link
    step = look(link, saturdays, "03-28 12:05", saturday)
    assert ["has already started" in text for text in step.texts] == [True]


def test_a_new_york_series_keeps_its_keys_across_both_clock_changes():
    # New York changes its clocks on 14 March, Warsaw on 28 March.
    days = ("03-13 09:00", "03-15 09:00", "03-29 09:00")
    first, found = in_zone("America/New_York", "03-01 09:00", *days)
    link = replace(of(first, minutes_before=20 * 24 * 60), looked_at=at("03-01 00:00"))
    link = look(link, found, "03-12 12:00", first).link
    known = set(link.announced)
    assert len(known) == 3
    later = ("03-14 10:00", "03-16 10:00", "03-30 10:00")
    moved, found = in_zone("America/New_York", "03-02 10:00", *later)
    assert expected_at(link, [moved], WARSAW) == [("s", e.start) for e in found]
    step = look(link, found, "03-12 12:05", moved)
    assert len(step.sent) == 3 and set(step.link.announced) == known


def test_an_edited_zone_keeps_the_keys():
    first, found = in_zone("UTC", "01-02 23:30", "03-20 23:30", "04-03 23:30")
    link = look(of(first, minutes_before=20 * 24 * 60), found, "03-15 12:00", first).link
    known = set(link.announced)
    # The same clock time, but in Warsaw, and then an hour later: the next day.
    for start, days in [
        ("01-02 23:30", ("03-20 23:30", "04-03 23:30")),
        ("01-03 00:30", ("03-21 00:30", "04-04 00:30")),
    ]:
        moved, found = in_zone("Europe/Warsaw", start, *days)
        assert expected_at(link, [moved], WARSAW) == [("s", e.start) for e in found]
        step = look(link, found, "03-15 12:05", moved)
        assert len(step.sent) == 2 and set(step.link.announced) == known
        link = step.link


def test_expected_times_are_in_utc():
    # 02:30 comes twice on 31 October, and then local times of two zones are never equal.
    first, found = in_zone("Europe/Warsaw", "10-30 02:30", "10-31 02:30")
    link = replace(of(first, minutes_before=24 * 60), looked_at=at("10-29 00:00"))
    link = look(link, found, "10-30 12:00", first).link
    [(_, expected)] = expected_at(link, [first], WARSAW)
    assert expected == found[0].start.astimezone(UTC) and expected.tzinfo is UTC


def test_a_series_whose_first_date_is_in_the_hour_that_the_clocks_skip():
    # Google may give the first one an hour later than the others.
    first, found = in_zone("Europe/Warsaw", "03-28 03:30", "03-28 03:30", "03-29 02:30")
    before, early = in_zone("Europe/Warsaw", "03-28 01:30", "03-28 01:30", "03-29 01:30")
    link = look(of(before, minutes_before=2 * 24 * 60), early, "03-27 12:00", before).link
    step = look(link, found, "03-27 12:05", first)
    assert len(step.sent) == 2 and set(step.link.announced) == set(link.announced)
    # Both times are named, because it isn't known which one Google uses for the others.
    for hour in ("02:30", "03:30"):
        assert ("s", at(f"03-29 {hour}")) in expected_at(link, [first], WARSAW)
    assert ("s", at("03-28 03:30")) in expected_at(link, [first], WARSAW)


def all_day(*days: int) -> list[Event]:
    return [
        event(f"01-{n:02}", id=f"e{n}", series_id="s", original_start=f"2027-01-{n:02}")
        for n in days
    ]


@pytest.mark.parametrize(
    ("times", "said"),
    [
        ({"days_before": 0, "at": time(8)}, "01-05 08:00"),
        ({"days_before": 1, "at": time(18)}, "01-04 18:00"),
    ],
)
def test_an_all_day_event_cancelled_on_its_own_day(times, said):
    times = {"minutes_before": None} | times
    present, link = series("01-04"), every(series_start="2027-01-04", **times)
    link = replace(link, looked_at=at("01-04 17:00"))
    step = look(link, all_day(5, 6), said, present)
    assert step.sent == ("e5",)
    # For every occurrence: silent, and not sent again when it is restored.
    step = look(step.link, all_day(6), "01-05 09:00", present)
    assert step.texts == []
    assert look(step.link, all_day(5, 6), "01-05 10:00", present).texts == []
    # But if no other is left, or it is for this event only, the removal is said.
    last = look(link, all_day(5), said, present).link
    single = look(one(**times), [event("01-05")], said).link
    for told in (last, single):
        assert ended(step := look(told, [], "01-05 09:00", present)) and len(step.texts) == 1
        assert look(told, [], "01-06 00:00", present) == Step([], None, None)


def test_restored_within_the_few_minutes_after_its_start():
    link = look(every(minutes_before=0), days(4, 5), "01-04 14:00").link
    link = look(link, days(5), "01-04 14:01").link
    assert look(link, days(4, 5), "01-04 14:03").texts == []


def test_an_old_half_that_moves_has_one_more_on_the_day_of_the_split():
    link = follow_split(every(), days(6)[0], "new", WARSAW, [series()])
    new, present = days(6, 7, series_id="new"), series("01-06 14:00", "new")
    # Google keeps the end of the old half, just before 14:00 on the 6th.
    old, moved = days(4, 5, 6, hour="12:00"), series("01-04 12:00")
    link = look(link, [*old[2:], *new], "01-06 11:00", moved, present).link
    step = look(link, [*old[2:], *new], "01-06 11:30", moved, present)
    assert step.texts == ["Reminder: Dentist at 12:00"]
    assert ("s", at("01-06 12:00")) in expected_at(step.link, [moved, present], WARSAW)
    step = look(step.link, [*old[2:], *new], "01-06 13:30", moved, present)
    assert step.texts == ["Reminder: Dentist at 14:00"]


def test_a_split_at_the_extra_one_of_an_old_half():
    whole, old = [series()], [series("01-04 12:00")]
    extra = days(6, hour="12:00")
    several, single = (
        follow_split(x, days(6)[0], "new", WARSAW, whole) for x in (every(), one_of_series(6))
    )
    present = [*old, series("01-06 14:00", "new")]
    link = look(several, [*extra, *days(6, series_id="new")], "01-06 11:30", *present).link
    link, single = (follow_split(x, extra[0], "n2", WARSAW, present) for x in (link, single))
    present.append(series("01-06 12:20", "n2"))
    assert expected_at(single, present, WARSAW) == [("new", at("01-06 14:00"))]
    # It is still the same one: announced for 12:20, and for 12:00 when it moves back.
    for hour in ("12:20", "12:00"):
        present[-1] = series(f"01-06 {hour}", "n2")
        split = days(6, hour=hour, series_id="n2")
        assert ("n2", at(f"01-06 {hour}")) in expected_at(link, present, WARSAW)
        step = look(link, [*split, *days(6, series_id="new")], "01-06 11:55", *present)
        assert step.texts == [f"Reminder: Dentist at {hour}"]
        link = step.link


def test_an_old_half_that_has_an_extra_one_after_each_split():
    link, present = every(), [series()]
    first = {"new": "14:00", "n2": "12:00", "n3": "10:00"}
    # Each time, the old half ends before that hour of the 6th and then moves 2 hours earlier.
    for start, (id, hour) in zip(("12:00", "10:00", "08:00"), first.items(), strict=True):
        link = follow_split(link, days(6, hour=hour)[0], id, WARSAW, present)
        present = [series(f"01-04 {start}"), *present[1:], series(f"01-06 {hour}", id)]
    events = [days(6, hour=hour, series_id=id)[0] for id, hour in first.items()]
    events.append(days(6, hour="08:00")[0])
    step = look(replace(link, minutes_before=12 * 60), events, "01-06 07:00", *present)
    assert step.texts[0].count("Reminder") == 4 and len(step.link.announced) == 4
    assert set(expected_at(step.link, present, WARSAW)) == {
        *((id, at(f"01-06 {hour}")) for id, hour in first.items()),
        ("s", at("01-06 08:00")),
    }


def test_an_old_series_that_was_not_ended_repeats_nothing_but_isnt_ignored():
    two_days = every(minutes_before=2 * 24 * 60)
    link = look(two_days, days(4, 5, 6), "01-03 14:00").link  # 4 and 5 are announced
    link = follow_split(link, days(5)[0], "new", WARSAW, [series()])
    new = days(5, 6, hour="16:00", series_id="new")
    both, present = [*days(4, 5, 6), *new], [series(), series("01-05 16:00", "new")]
    step = look(link, both, "01-03 16:30", *present)
    assert step.texts == ["Reminder: Dentist on 2027-01-05 at 16:00"]
    assert look(step.link, both, "01-03 16:35", *present).texts == []
    # Both events of the 6th are in the calendar.
    step = look(step.link, both, "01-04 14:00", *present)
    assert step.texts == ["Reminder: Dentist on 2027-01-06 at 14:00"]
    step = look(step.link, both, "01-04 16:00", *present)
    assert step.texts == ["Reminder: Dentist on 2027-01-06 at 16:00"]


def test_an_old_series_that_was_not_ended_repeats_no_line():
    link = follow_split(every(), days(5)[0], "new", WARSAW, [series()])
    both = [*days(5, 6), *days(5, 6, series_id="new")]
    step = look(link, both, "01-05 13:30", series(), series("01-05 14:00", "new"))
    assert step.texts == ["Reminder: Dentist at 14:00"]


def test_a_split_can_be_followed_before_it_is_made():
    two_days = every(minutes_before=2 * 24 * 60)
    before = look(two_days, days(4, 5, 6), "01-03 14:00").link
    link = follow_split(before, days(5)[0], "new", WARSAW, [series()])
    # As long as there is no new series, or if it was never made, all is as it was.
    assert expected_at(link, [series()], WARSAW) == expected_at(before, [series()], WARSAW)
    later, moved = days(4, 5, 6, hour="15:00"), series("01-04 15:00")
    for events, present, now in [
        (days(4, 5, 6), series(), "01-03 14:05"),
        (later, moved, "01-03 15:00"),
        (days(4, 5, 6), series(), "01-03 15:05"),
    ]:
        step, plain = look(link, events, now, present), look(before, events, now, present)
        assert step.texts == plain.texts
        assert replace(step.link, split_off={}) == plain.link
        link, before = step.link, plain.link


def one_of(present: Event, occurrence: Event) -> EventLink:
    link = of(present, looked_at=None)
    planned = occurrence.original_start
    return replace(link, every=False, event_id=occurrence.id, original_start=planned)


def one_of_series(day: int) -> EventLink:
    return one_of(series(), days(day)[0])


def test_where_to_look_for_one_event_of_a_series():
    link = one_of_series(6)
    assert expected_at(link, [series()], WARSAW) == [("s", at("01-06 14:00"))]
    assert expected_at(link, [series("01-05 15:00")], WARSAW) == [("s", at("01-07 15:00"))]
    assert expected_at(link, [], WARSAW) == []


def test_where_to_look_for_one_event_goes_by_the_clock_of_its_series():
    first, [found] = in_zone("UTC", "01-02 14:00", "03-27 14:00")
    link = one_of(first, found)
    moved, [later] = in_zone("UTC", "01-03 14:00", "03-28 14:00")
    assert expected_at(link, [moved], WARSAW) == [("s", later.start)]
    # Also if the series is in another zone by now.
    moved, [later] = in_zone("Europe/Warsaw", "01-03 14:00", "03-28 14:00")
    assert expected_at(link, [moved], WARSAW) == [("s", later.start)]


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize("hour", ["14:00", "16:00"])
def test_one_event_in_the_split_part_is_followed(sent, hour):
    old = days(6)[0]
    now = "01-06 13:30" if sent else "01-06 13:00"
    link = look(one_of_series(6), [old], now).link
    link = follow_split(link, days(5)[0], "new", WARSAW, [series()])
    present = [series(), series(f"01-05 {hour}", "new")]
    assert expected_at(link, present, WARSAW) == [("new", at(f"01-06 {hour}"))]
    moved = days(6, hour=hour, series_id="new")
    step = look(link, moved, "01-06 13:35", *present)
    again = not sent and hour == "14:00"
    assert step.texts == (["Reminder: Dentist at 14:00"] if again else [])
    if hour == "16:00":
        step = look(step.link, moved, "01-06 15:30", *present)
        assert step.texts == ["Reminder: Dentist at 16:00"]


def test_one_event_before_the_split_stays_in_the_old_series():
    link = follow_split(one_of_series(4), days(5)[0], "new", WARSAW, [series()])
    present = [series(), series("01-05 16:00", "new")]
    assert expected_at(link, present, WARSAW) == [("s", at("01-04 14:00"))]


def test_where_to_look_for_expected_occurrences():
    link = look(every(), days(4, 5), "01-04 13:30").link
    assert set(expected_at(link, [series("01-04 15:00")], WARSAW)) == {
        ("s", at("01-04 15:00")),
        ("s", at("01-05 15:00")),
    }
    assert set(expected_at(link, [series("01-04")], WARSAW)) == {
        ("s", date(2027, 1, 4)),
        ("s", date(2027, 1, 5)),
    }
    assert expected_at(link, [], WARSAW) == []  # the series is gone
    assert expected_at(one(), [], WARSAW) == []


def test_a_reminder_time_that_passed_before_the_link_was_made_is_skipped():
    link = skip_passed(every(minutes_before=24 * 60), days(4, 5, 6), at("01-04 13:00"), WARSAW)
    step = look(link, days(4, 5, 6), "01-04 13:00")
    assert step.texts == [] and step.link.remind_at == at("01-04 14:00")
    assert step.link.starts_at == at("01-05 14:00")
    # One that moves earlier is sent at once, whether it was skipped or not.
    moved = [event("01-04 13:30", "01-04 14:00"), event("01-05 10:00", "01-05 14:00")]
    step = look(step.link, [*moved, *days(6)], "01-04 13:05")
    assert step.texts == ["Reminder: Dentist at 13:30\nReminder: Dentist on 2027-01-05 at 10:00"]
    assert step.sent == ("e_01-04 14:00", "e_01-05 14:00")


def test_occurrences_missed_while_nothing_ran_give_one_message():
    link = look(every(), days(4, 5, 6, 7, 8), "01-04 13:00").link
    step = look(link, days(4, 5, 6, 7, 8), "01-07 13:45")
    assert step.texts == [
        "Reminder: Dentist at 14:00",
        "3 events of Dentist have already started, and I didn't remind you in time. "
        "The last was on 2027-01-06 at 14:00.",
    ]
    assert step.sent == ("e_01-07 14:00",)
    assert look(step.link, days(6, 7, 8), "01-07 13:50").texts == []


def test_the_last_occurrences_were_missed():
    link = look(every(), days(4), "01-04 13:00").link
    step = look(link, days(4), "01-04 14:10")
    assert step.texts == [
        "Dentist at 14:00 has already started, and I didn't remind you in time. "
        "I removed its reminder."
    ]
    assert ended(step)


def test_an_occurrence_going_on_when_the_link_is_made_was_not_missed():
    link = skip_passed(every(looked_at=None), days(4, 5), at("01-04 14:20"), WARSAW)
    assert stays_quiet(look(link, days(4, 5), "01-04 14:20"), "01-04 14:20")


def test_every_occurrence_when_google_cant_be_reached():
    link = look(every(), days(4, 5, 6), "01-04 13:00").link
    step = fail(link, "01-04 13:30")
    assert step.texts == [f"Reminder: Dentist at 14:00\n{UNCHECKED}"]
    assert step.sent == ("e_01-04 14:00",)
    assert fail(step.link, "01-05 13:30").texts == []
    # The one that couldn't be known is mentioned, and the one sent isn't.
    step = look(step.link, days(4, 5, 6), "01-05 15:30")
    assert step.texts == ["Dentist at 14:00 has already started, and I didn't remind you in time."]
    assert step.link.starts_at == at("01-06 14:00")


def test_a_link_that_knows_nothing_yet_waits():
    assert stays_quiet(fail(one(), "01-04 13:00"), "01-04 13:00")


def test_times_are_in_utc():
    step = look(one(), [event()], "01-04 13:27")
    times = [step.next_look, step.link.starts_at, step.link.remind_at]
    assert all(value.tzinfo is UTC for value in times)
    assert replace(step.link, looked_at=None) == one(
        title="Dentist", starts_at=at("01-04 14:00"), remind_at=at("01-04 13:30")
    )
