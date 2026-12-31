from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.events import (
    Event,
    EventRepeat,
    days_of,
    from_google,
    has_values,
    new_times,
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


@pytest.mark.parametrize("extra", ["hangoutLink", "conferenceData", "attachments"])
def test_a_video_link_or_file_is_noted(extra):
    assert timed(**{extra: "something"}).has_extras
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
