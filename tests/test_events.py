from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.events import Event, days_of, from_google, show_when, starts_at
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
