from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.events import (
    Event,
    EventRepeat,
    days_of,
    end_before,
    from_google,
    has_values,
    new_times,
    rest_of,
    shift_rule,
    show_when,
    starts_at,
    to_google_times,
    to_rule,
    with_end,
)
from tests.fakes import WARSAW


def event(start: str, end: str, /, **fields: Any) -> Event:
    """A date is all day, with Google's end: the day after."""
    key = "dateTime" if "T" in start else "date"
    item = {"id": "e", "etag": '"1"', "status": "confirmed", "summary": "Dentist"}
    return from_google("home", item | {"start": {key: start}, "end": {key: end}} | fields)


def timed(**fields: Any) -> Event:
    return event("2027-01-04T14:00:00+01:00", "2027-01-04T15:00:00+01:00", **fields)


# Reading Google's answer


def test_an_ordinary_event():
    found = timed(location="12 High Street", description="Bring the card")
    assert found == Event(
        calendar_id="home",
        id="e",
        etag='"1"',
        title="Dentist",
        start=datetime.fromisoformat("2027-01-04T14:00:00+01:00"),
        end=datetime.fromisoformat("2027-01-04T15:00:00+01:00"),
        place="12 High Street",
        description="Bring the card",
    )
    assert not found.all_day
    assert not found.cancelled


def test_an_all_day_event_ends_on_its_real_last_day():
    found = event("2027-01-04", "2027-01-06")
    assert found.all_day
    assert (found.start, found.end) == (date(2027, 1, 4), date(2027, 1, 5))


def test_an_all_day_event_without_a_length_lasts_one_day():
    found = event("2027-01-04", "2027-01-04")
    assert (found.start, found.end) == (date(2027, 1, 4), date(2027, 1, 4))
    assert days_of(found, WARSAW) == [date(2027, 1, 4)]


@pytest.mark.parametrize("fields", [{"summary": ""}, {"summary": None}])
def test_a_missing_title_is_said(fields):
    assert timed(**fields).title == "(no title)"


def test_an_event_seen_only_as_busy():
    times = {
        "start": {"dateTime": "2027-01-04T14:00:00+01:00"},
        "end": {"dateTime": "2027-01-04T15:00:00+01:00"},
    }
    hidden = {"id": "e", "etag": "1", "status": "confirmed", "visibility": "private"} | times
    assert from_google("home", hidden).busy_only
    # The owner's own private events, with and without a title.
    assert not from_google("home", hidden | {"summary": "Dentist"}).busy_only
    assert not from_google("home", hidden | {"organizer": {"self": True}}).busy_only
    assert not timed().busy_only


def test_guests_are_everyone_but_the_calendar_itself():
    me = {"email": "ada@example.com", "self": True, "responseStatus": "accepted"}
    guest = {"email": "guest@example.com", "responseStatus": "declined"}
    found = timed(attendees=[me, guest])
    assert found.guests == ("guest@example.com",)
    assert not found.more_guests
    assert not found.declined
    assert timed(attendees=[me]).guests == ()
    assert timed().guests == ()


def test_guests_that_google_leaves_out_are_noted():
    me = {"email": "ada@example.com", "self": True}
    found = timed(attendees=[me], attendeesOmitted=True)
    assert (found.guests, found.more_guests) == ((), True)


def test_a_declined_event():
    me = {"email": "ada@example.com", "self": True, "responseStatus": "declined"}
    assert timed(attendees=[me]).declined


def test_the_organiser_is_named_only_if_it_is_someone_else():
    boss = {"email": "boss@example.com"}
    assert timed(organizer=boss).organiser == "boss@example.com"
    assert timed(organizer=boss | {"displayName": "Grace"}).organiser == "Grace"
    assert not timed(organizer=boss).own
    # The calendar's own address is its ID, which is never shown.
    own = timed(organizer={"email": "home", "self": True})
    assert (own.organiser, own.own) == ("", True)


@pytest.mark.parametrize(
    "extra",
    [
        {"hangoutLink": "https://meet.example.com/x"},
        {"conferenceData": {"conferenceId": "x", "signature": "changes"}},
        {"conferenceData": {}, "attachments": [{"fileUrl": "https://files.example.com/1"}]},
        {"attachments": [{"title": "Notes"}]},
    ],
)
def test_a_video_link_or_file_is_noted(extra):
    assert timed(**extra).has_extras
    assert "changes" not in str(timed(**extra).extras)
    assert not timed().has_extras


def test_a_series_and_its_occurrence():
    start = {"dateTime": "2027-01-04T14:00:00+01:00", "timeZone": "Europe/Warsaw"}
    series = timed(recurrence=["RRULE:FREQ=WEEKLY"], start=start)
    assert (series.rule, series.zone) == (("RRULE:FREQ=WEEKLY",), "Europe/Warsaw")
    occurrence = timed(recurringEventId="s", originalStartTime=start)
    assert occurrence.series_id == "s"
    assert occurrence.original_start == "2027-01-04T14:00:00+01:00"
    all_day = event(
        "2027-01-05", "2027-01-06", recurringEventId="s", originalStartTime={"date": "2027-01-04"}
    )
    assert all_day.original_start == "2027-01-04"


@pytest.mark.parametrize(
    ("original", "start"),
    [
        ({"date": "2027-01-04"}, date(2027, 1, 4)),
        (
            {"dateTime": "2027-01-04T14:00:00+01:00"},
            datetime.fromisoformat("2027-01-04T14:00:00+01:00"),
        ),
    ],
)
def test_a_cancelled_occurrence_has_only_its_original_start(original, start):
    item = {"id": "s_1", "status": "cancelled", "recurringEventId": "s"}
    found = from_google("home", item | {"originalStartTime": original})
    assert found.cancelled
    assert (found.start, found.end) == (start, start)


def test_the_kind_of_event_is_kept():
    assert timed().kind == "default"
    assert timed(eventType="birthday").kind == "birthday"


# Days and times


@pytest.mark.parametrize(
    ("start", "end", "days"),
    [
        ("2027-01-04T23:00:00+01:00", "2027-01-05T01:00:00+01:00", [4, 5]),
        ("2027-01-04T22:00:00+01:00", "2027-01-05T00:00:00+01:00", [4]),
        ("2027-01-04T00:00:00+01:00", "2027-01-04T00:00:00+01:00", [4]),  # no length
        ("2027-01-04T20:00:00-05:00", "2027-01-04T21:00:00-05:00", [5]),
        ("2027-01-04", "2027-01-07", [4, 5, 6]),
    ],
)
def test_the_days_an_event_touches(start, end, days):
    assert days_of(event(start, end), WARSAW) == [date(2027, 1, day) for day in days]


@pytest.mark.parametrize(
    ("start", "end", "shown"),
    [
        ("2027-01-04T14:00:00+01:00", "2027-01-04T15:00:00+01:00", "2027-01-04 14:00-15:00"),
        ("2027-01-04T20:00:00-05:00", "2027-01-04T21:00:00-05:00", "2027-01-05 02:00-03:00"),
        ("2027-07-04T12:00:00Z", "2027-07-04T13:00:00Z", "2027-07-04 14:00-15:00"),
        (
            "2027-01-04T23:00:00+01:00",
            "2027-01-05T01:00:00+01:00",
            "2027-01-04 23:00 to 2027-01-05 01:00",
        ),
        ("2027-01-04", "2027-01-05", "2027-01-04, all day"),
        ("2027-01-04", "2027-01-07", "2027-01-04 to 2027-01-06, all day"),
    ],
)
def test_times_are_shown_in_the_owners_zone(start, end, shown):
    assert show_when(event(start, end), WARSAW) == shown


def test_an_all_day_event_starts_at_local_midnight():
    start = starts_at(event("2027-07-04", "2027-07-05"), WARSAW)
    assert start.isoformat() == "2027-07-04T00:00:00+02:00"


def test_a_day_whose_midnight_is_skipped_starts_an_hour_later():
    santiago = ZoneInfo("America/Santiago")
    start = starts_at(event("2026-09-06", "2026-09-07"), santiago)
    assert start.isoformat() == "2026-09-06T01:00:00-03:00"


def test_a_timed_event_starts_in_the_owners_zone():
    start = starts_at(event("2027-01-04T20:00:00-05:00", "2027-01-04T21:00:00-05:00"), WARSAW)
    assert start.isoformat() == "2027-01-05T02:00:00+01:00"


# Writing


def local(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=WARSAW)


MONDAY = local("2027-01-04T14:00")


@pytest.mark.parametrize(
    ("repeat", "rule"),
    [
        (EventRepeat("day"), "FREQ=DAILY"),
        (EventRepeat("week"), "FREQ=WEEKLY"),
        (EventRepeat("week", (2, 0, 2)), "FREQ=WEEKLY;BYDAY=MO,WE"),
        (EventRepeat("month", count=3), "FREQ=MONTHLY;COUNT=3"),
        (EventRepeat("year"), "FREQ=YEARLY"),
        # The end of that day in Warsaw, in winter and in summer.
        (EventRepeat("day", until=date(2027, 2, 1)), "FREQ=DAILY;UNTIL=20270201T225959Z"),
        (EventRepeat("day", until=date(2027, 7, 1)), "FREQ=DAILY;UNTIL=20270701T215959Z"),
    ],
)
def test_the_rule_of_a_repeating_event(repeat, rule):
    assert to_rule(repeat, MONDAY) == rule


def test_an_all_day_rule_ends_on_a_plain_date():
    repeat = EventRepeat("week", (0,), until=date(2027, 2, 1))
    assert to_rule(repeat, date(2027, 1, 4)) == "FREQ=WEEKLY;BYDAY=MO;UNTIL=20270201"


@pytest.mark.parametrize(
    ("repeat", "why"),
    [
        (EventRepeat("day", until=date(2027, 2, 1), count=3), "not both"),
        (EventRepeat("week", (1, 2)), "weekday"),
        (EventRepeat("month", (0,)), "week"),
        (EventRepeat("day", until=date(2027, 1, 3)), "before"),
    ],
)
@pytest.mark.parametrize("start", [MONDAY, date(2027, 1, 4)])
def test_a_rule_that_makes_no_sense_is_refused(repeat, why, start):
    with pytest.raises(ValueError, match=why):
        to_rule(repeat, start)


def test_an_event_without_an_end_lasts_an_hour_or_a_day():
    assert with_end(MONDAY, None) == (MONDAY, local("2027-01-04T15:00"))
    assert with_end(date(2027, 1, 4), None) == (date(2027, 1, 4), date(2027, 1, 4))
    # The clock goes from 02:00 to 03:00.
    _, end = with_end(local("2027-03-28T01:30"), None)
    assert end.isoformat() == "2027-03-28T03:30:00+02:00"


@pytest.mark.parametrize(
    ("start", "end", "why"),
    [
        (MONDAY, MONDAY, "after"),
        (MONDAY, local("2027-01-04T13:00"), "after"),
        (date(2027, 1, 4), date(2027, 1, 3), "after"),
        (MONDAY, date(2027, 1, 4), "both"),
        (date(2027, 1, 4), MONDAY, "both"),
    ],
)
def test_an_end_that_does_not_fit_the_start_is_refused(start, end, why):
    with pytest.raises(ValueError, match=why):
        with_end(start, end)


def test_an_end_after_the_clock_goes_back_is_accepted():
    start = datetime(2027, 10, 31, 2, 45, tzinfo=WARSAW)
    end = datetime(2027, 10, 31, 2, 15, tzinfo=WARSAW, fold=1)
    assert with_end(start, end) == (start, end)


def test_a_new_start_keeps_the_length():
    assert new_times(timed(), local("2027-01-05T09:00"), None) == (
        local("2027-01-05T09:00"),
        local("2027-01-05T10:00"),
    )
    trip = event("2027-01-04", "2027-01-07")
    assert new_times(trip, date(2027, 2, 1), None) == (date(2027, 2, 1), date(2027, 2, 3))


def test_a_new_start_keeps_the_length_across_a_clock_change():
    night = event("2027-01-04T22:00:00+01:00", "2027-01-05T06:00:00+01:00")
    _, end = new_times(night, local("2027-03-27T22:00"), None)
    assert end.isoformat() == "2027-03-28T07:00:00+02:00"


def test_a_new_kind_of_start_gives_the_usual_length():
    trip = event("2027-01-04", "2027-01-07")
    assert new_times(trip, MONDAY, None) == (MONDAY, local("2027-01-04T15:00"))
    assert new_times(timed(), date(2027, 1, 5), None) == (date(2027, 1, 5), date(2027, 1, 5))


def test_a_new_end_keeps_the_start():
    end = local("2027-01-04T16:30")
    assert new_times(timed(), None, end) == (timed().start, end)
    with pytest.raises(ValueError, match="both"):
        new_times(timed(), None, date(2027, 1, 5))


def test_times_are_sent_with_the_day_after_and_without_the_other_kind():
    assert to_google_times(MONDAY, local("2027-01-04T15:00"), "Europe/Warsaw") == {
        "start": {
            "dateTime": "2027-01-04T14:00:00+01:00",
            "timeZone": "Europe/Warsaw",
            "date": None,
        },
        "end": {
            "dateTime": "2027-01-04T15:00:00+01:00",
            "timeZone": "Europe/Warsaw",
            "date": None,
        },
    }
    assert to_google_times(date(2027, 1, 4), date(2027, 1, 5), "Europe/Warsaw") == {
        "start": {"date": "2027-01-04", "dateTime": None, "timeZone": None},
        "end": {"date": "2027-01-06", "dateTime": None, "timeZone": None},
    }


def test_an_event_has_the_values_that_were_sent():
    found = timed(location="Cafe")
    times = to_google_times(MONDAY, local("2027-01-04T15:00"), "Europe/Warsaw")
    assert has_values(found, {"summary": "Dentist", "location": "Cafe", "description": ""} | times)
    assert not has_values(found, {"summary": "Dentist", "location": ""})
    assert not has_values(found, to_google_times(MONDAY, local("2027-01-04T16:00"), "UTC"))
    all_day = to_google_times(date(2027, 1, 4), date(2027, 1, 5), "UTC")
    assert not has_values(found, all_day)
    assert has_values(event("2027-01-04", "2027-01-06"), all_day)


@pytest.mark.parametrize(
    ("given", "same"),
    [
        ("RRULE:COUNT=4;byday=we,mo;FREQ=WEEKLY", True),
        ("RRULE:FREQ=WEEKLY;INTERVAL=1;WKST=MO;BYDAY=+MO,WE;COUNT=4", True),
        ("RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=5", False),
        ("RRULE:FREQ=WEEKLY;BYDAY=MO,TH;COUNT=4", False),
        ("RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4;WKST=SU", False),
        ("EXDATE:20270106T130000Z", False),
    ],
)
def test_a_rule_is_compared_by_its_meaning(given, same):
    found = timed(recurrence=["RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4"])
    assert has_values(found, {"recurrence": [given]}) == same


# Rules of a series


def rrule(text: str) -> tuple[str, ...]:
    return (f"RRULE:{text}",)


@pytest.mark.parametrize(
    ("rule", "days", "shifted"),
    [
        ("FREQ=WEEKLY;BYDAY=MO", 2, "FREQ=WEEKLY;BYDAY=WE"),
        ("FREQ=WEEKLY;BYDAY=MO,WE;COUNT=5", 1, "FREQ=WEEKLY;BYDAY=TU,TH;COUNT=5"),
        ("FREQ=WEEKLY;BYDAY=MO", -1, "FREQ=WEEKLY;BYDAY=SU"),
        ("FREQ=WEEKLY;BYDAY=MO,FR", 7, "FREQ=WEEKLY;BYDAY=MO,FR"),
        ("FREQ=WEEKLY", 2, "FREQ=WEEKLY"),
        ("FREQ=DAILY;INTERVAL=3", 1, "FREQ=DAILY;INTERVAL=3"),
        ("FREQ=WEEKLY;BYDAY=2TU", 1, None),
        ("FREQ=MONTHLY;BYDAY=2TU", 1, None),
        ("FREQ=MONTHLY;BYDAY=2TU", 7, None),
        ("FREQ=MONTHLY;BYDAY=2TU", 0, "FREQ=MONTHLY;BYDAY=2TU"),
        ("FREQ=MONTHLY;BYMONTHDAY=5", 3, "FREQ=MONTHLY;BYMONTHDAY=8"),
        ("FREQ=MONTHLY;BYMONTHDAY=5", -5, None),
        ("FREQ=MONTHLY;BYMONTHDAY=5", 24, None),  # Not every month has a 29th.
        ("FREQ=MONTHLY;BYMONTHDAY=31", -3, None),
        ("FREQ=MONTHLY;BYMONTHDAY=-1", -1, None),
        ("FREQ=MONTHLY;BYSETPOS=1;BYDAY=MO", 1, None),
        ("FREQ=WEEKLY;BYMONTH=1", 1, None),
        ("FREQ=DAILY;BYHOUR=9", 0, None),
        ("FREQ=HOURLY", 1, None),
        # Every second week: the days must stay in the same week as each other.
        ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE", 1, "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU,TH"),
        ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,FR", 3, None),
        ("FREQ=WEEKLY;INTERVAL=2;BYDAY=FR", 3, "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"),
        ("FREQ=WEEKLY;UNTIL=20270131", 2, "FREQ=WEEKLY;UNTIL=20270202"),
        ("FREQ=WEEKLY;UNTIL=soon", 2, None),
    ],
)
def test_a_rule_moves_by_days_only_if_that_is_safe(rule, days, shifted):
    assert shift_rule(rrule(rule), days) == (rrule(shifted) if shifted else None)


@pytest.mark.parametrize("extra", ["RRULE:FREQ=DAILY", "RDATE:20270106", "EXDATE:20270106"])
def test_a_rule_of_several_lines_is_not_moved(extra):
    assert shift_rule((*rrule("FREQ=WEEKLY"), extra), 1) is None
    assert shift_rule((), 1) is None


@pytest.mark.parametrize(
    ("rule", "start", "days", "safe"),
    [
        ("FREQ=MONTHLY", date(2027, 1, 5), 3, True),
        ("FREQ=MONTHLY", date(2027, 1, 28), 1, False),
        ("FREQ=MONTHLY", date(2027, 1, 31), -4, False),
        ("FREQ=YEARLY", date(2027, 12, 31), -1, True),
        ("FREQ=YEARLY", date(2027, 1, 31), 1, False),
        ("FREQ=YEARLY", date(2028, 2, 28), 1, False),
        ("FREQ=YEARLY", date(2028, 2, 29), -1, False),
        ("FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=5", date(2027, 1, 5), 1, True),
    ],
)
def test_a_rule_without_a_day_takes_it_from_the_start(rule, start, days, safe):
    moved = shift_rule(rrule(rule), days, start)
    assert (moved is not None) == safe


@pytest.mark.parametrize(
    ("until", "hours", "moved"),
    [
        ("20270131T225959Z", 2, "20270201T005959Z"),
        ("20270131T225959Z", -3, "20270131T195959Z"),
        # By the local clock: 23:59:59 in winter to 00:59:59 in summer time.
        ("20270327T225959Z", 25, "20270328T225959Z"),
    ],
)
def test_the_end_of_a_series_moves_with_it(until, hours, moved):
    shift = timedelta(hours=hours)
    rule = rrule(f"FREQ=DAILY;UNTIL={until}")
    assert shift_rule(rule, 0, MONDAY, shift) == rrule(f"FREQ=DAILY;UNTIL={moved}")


def test_a_series_ends_before_a_date():
    third = local("2027-01-18T14:00")
    ended = rrule("FREQ=WEEKLY;UNTIL=20270118T125959Z")
    assert end_before(rrule("FREQ=WEEKLY"), third) == ended
    assert end_before(rrule("FREQ=WEEKLY;COUNT=4"), third) == ended
    assert end_before(rrule("FREQ=WEEKLY;UNTIL=20280101T000000Z"), third) == ended
    assert end_before(ended, third) == ended
    assert end_before(rrule("FREQ=DAILY;COUNT=4"), date(2027, 1, 6)) == rrule(
        "FREQ=DAILY;UNTIL=20270105"
    )
    several = (*rrule("FREQ=WEEKLY"), "EXDATE:20270111T130000Z")
    assert end_before(several, third) == (*ended, "EXDATE:20270111T130000Z")


def test_the_rest_of_a_series_has_the_events_that_are_left():
    assert rest_of(rrule("FREQ=WEEKLY;COUNT=4;BYDAY=MO"), 2) == rrule(
        "FREQ=WEEKLY;COUNT=2;BYDAY=MO"
    )
    for rule in ("FREQ=WEEKLY", "FREQ=WEEKLY;UNTIL=20270131"):
        assert rest_of(rrule(rule), 2) == rrule(rule)


@pytest.mark.parametrize("days", [0, 1, -1])
@pytest.mark.parametrize("every", ["", "INTERVAL=2;"])
@pytest.mark.parametrize(
    ("rule", "on", "off"),
    [
        ("FREQ=WEEKLY;{}BYDAY=MO", date(2027, 1, 4), date(2027, 1, 3)),
        ("FREQ=DAILY;{}BYDAY=MO,TU", date(2027, 1, 5), date(2027, 1, 6)),
        ("FREQ=MONTHLY;{}BYMONTHDAY=5", date(2027, 1, 5), date(2027, 1, 10)),
        ("FREQ=YEARLY;{}BYMONTH=3;BYMONTHDAY=5", date(2027, 3, 5), date(2027, 1, 5)),
        ("FREQ=YEARLY;{}BYMONTH=3", date(2027, 3, 5), date(2027, 1, 5)),
    ],
)
def test_a_series_that_starts_on_another_day_than_its_rule_names_is_not_moved(
    rule, on, off, every, days
):
    """Its first start decides which weeks, months or years count."""
    given = rrule(rule.format(every))
    assert shift_rule(given, days, on) is not None
    assert shift_rule(given, days, off) is None


@pytest.mark.parametrize(
    ("rule", "start", "fits"),
    [
        ("FREQ=MONTHLY;BYDAY=2TU", date(2027, 1, 12), True),
        ("FREQ=MONTHLY;BYDAY=2TU", date(2027, 1, 5), False),
        ("FREQ=MONTHLY;BYDAY=-1FR", date(2027, 1, 29), True),
        ("FREQ=MONTHLY;BYDAY=-1FR", date(2027, 1, 22), False),
        ("FREQ=MONTHLY;BYMONTHDAY=-1", date(2027, 1, 31), True),
        ("FREQ=MONTHLY;BYMONTHDAY=-1", date(2027, 1, 30), False),
    ],
)
def test_another_time_on_the_same_day_also_needs_a_start_that_the_rule_names(rule, start, fits):
    assert (shift_rule(rrule(rule), 0, start) is not None) == fits


def test_usual_looks_count_as_none():
    assert timed(visibility="default", transparency="opaque") == timed()
    assert timed(colorId="5").looks == (("colorId", "5"),)
