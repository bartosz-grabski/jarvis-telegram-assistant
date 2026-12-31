import logging
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from googleapiclient.errors import HttpError

from assistant.calendars import (
    CalendarClosed,
    CalendarError,
    Calendars,
    TryAgain,
    may_answer_later,
)
from assistant.config import Limits
from assistant.events import Event, from_google, original_start, version
from assistant.models import EventLink, PendingEvent
from tests.fakes import WARSAW, FakeCalendar, http_error

HOME, WORK = "home@example.com", "work@example.com"
BOT = "assistant@PROJECT_ID.iam.gserviceaccount.com"
DAY = date(2027, 1, 4)


@pytest.fixture
def google() -> FakeCalendar:
    return FakeCalendar()


@pytest.fixture
def waits() -> list[float]:
    return []


@pytest.fixture
def make(google, waits):
    """Builds Calendars on the fake. `limits` are the ones that differ from the defaults."""

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    def build(*ids: str, **limits: int) -> Calendars:
        return Calendars(google, ids, BOT, 15, WARSAW, Limits(**limits), sleep)

    return build


@pytest.fixture
def calendars(make) -> Calendars:
    return make(HOME, WORK)


def add(google: FakeCalendar, id: str, start: str, end: str, calendar: str = HOME, **fields: Any):
    """Times are 2027-01-04 in Warsaw."""
    google.add(calendar, id, f"{DAY}T{start}:00+01:00", f"{DAY}T{end}:00+01:00", **fields)


def add_series(google: FakeCalendar, rule: str = "FREQ=DAILY;COUNT=4") -> None:
    """At 09:00 in Warsaw, from 2027-01-04. An occurrence's ID holds its start in UTC."""
    add(google, "s", "09:00", "09:30", recurrence=[f"RRULE:{rule}"])
    for key in ("start", "end"):
        google.events_by_id["s"][key]["timeZone"] = "Europe/Warsaw"


async def ids(calendars: Calendars, first: date = DAY, last: date | None = None) -> list[str]:
    return [e.id for e in (await calendars.between(first, last or first))[0]]


# Which calendars


def test_only_listed_calendars_can_be_used(calendars):
    assert calendars.require(WORK) == WORK
    with pytest.raises(CalendarClosed) as caught:
        calendars.require("other@example.com")
    assert "other@example.com" not in str(caught.value)


async def test_an_unlisted_calendar_is_never_called(calendars, google):
    google.add("other", "e", "2027-01-04", "2027-01-05")
    with pytest.raises(CalendarClosed):
        await calendars.find("other", "e")
    series = from_google("other", google.events_by_id["e"])
    with pytest.raises(CalendarClosed):
        await calendars.occurrences(series, datetime(2027, 1, 4, tzinfo=WARSAW))
    assert google.calls == []


async def test_no_calendars_names_the_guide(make, google):
    with pytest.raises(CalendarClosed, match=r"docs/features\.md"):
        await make().between(DAY, DAY)
    with pytest.raises(CalendarClosed, match=r"docs/features\.md"):
        await make().find(HOME, "e")
    assert google.calls == []


# Listing


async def test_events_of_all_calendars_come_in_order_of_start(calendars, google):
    add(google, "late", "15:00", "16:00")
    add(google, "middle", "10:00", "11:00", WORK)
    add(google, "early", "08:00", "09:00")
    google.add(HOME, "all day", "2027-01-04", "2027-01-05")
    events, cut_off = await calendars.between(DAY, DAY)
    assert [e.id for e in events] == ["all day", "early", "middle", "late"]
    assert events[2].calendar_id == WORK
    assert not cut_off


async def test_calendars_are_read_at_the_same_time(calendars, google):
    both = threading.Barrier(2, timeout=5)
    answer = google._listed

    def wait_for_the_other(*args: Any, **options: Any) -> dict:
        both.wait()
        return answer(*args, **options)

    google._listed = wait_for_the_other
    assert await ids(calendars) == []


async def test_working_location_and_declined_events_are_left_out(calendars, google):
    me = {"email": HOME, "self": True}
    add(google, "declined", "08:00", "09:00", attendees=[me | {"responseStatus": "declined"}])
    add(google, "accepted", "09:00", "10:00", attendees=[me | {"responseStatus": "accepted"}])
    google.add(HOME, "office", "2027-01-04", "2027-01-05", eventType="workingLocation")
    google.add(HOME, "birthday", "2027-01-04", "2027-01-05", eventType="birthday")
    assert await ids(calendars) == ["birthday", "accepted"]


async def test_an_all_day_event_without_a_length_is_listed(calendars, google):
    google.zone = ZoneInfo("America/New_York")  # its midnight is within the Warsaw day
    google.add(HOME, "odd", "2027-01-04", "2027-01-04")
    assert await ids(calendars) == ["odd"]


async def test_a_series_is_listed_as_its_occurrences(calendars, google):
    add_series(google)
    assert await ids(calendars, DAY, date(2027, 1, 5)) == [
        "s_20270104T080000Z",
        "s_20270105T080000Z",
    ]


@pytest.mark.parametrize(
    ("day", "before", "after"),
    [("2027-03-28", "+01:00", "+02:00"), ("2027-10-31", "+02:00", "+01:00")],
)
async def test_a_day_with_a_clock_change_is_whole(calendars, google, day, before, after):
    this = date.fromisoformat(day)
    yesterday, tomorrow = this - timedelta(days=1), this + timedelta(days=1)
    google.add(HOME, "eve", f"{yesterday}T23:00:00{before}", f"{this}T00:00:00{before}")
    google.add(HOME, "first", f"{this}T00:00:00{before}", f"{this}T00:30:00{before}")
    google.add(HOME, "last", f"{this}T23:30:00{after}", f"{tomorrow}T00:00:00{after}")
    google.add(HOME, "next", f"{tomorrow}T00:00:00{after}", f"{tomorrow}T01:00:00{after}")
    assert await ids(calendars, this) == ["first", "last"]


@pytest.mark.parametrize("zone", ["America/New_York", "Asia/Tokyo"])
async def test_an_all_day_event_keeps_its_date_in_a_calendar_of_another_zone(
    calendars, google, zone
):
    google.zone = ZoneInfo(zone)
    google.add(HOME, "before", "2027-01-03", "2027-01-04")
    google.add(HOME, "today", "2027-01-04", "2027-01-05")
    google.add(HOME, "after", "2027-01-05", "2027-01-06")
    assert await ids(calendars) == ["today"]


@pytest.mark.parametrize("page_size", [250, 2])
async def test_a_long_list_is_cut_off(make, google, page_size):
    google.page_size = page_size
    for hour in range(8, 13):
        add(google, f"home {hour}", f"{hour:02}:00", f"{hour:02}:30")
    add(google, "work", "08:15", "08:45", WORK)
    calendars = make(HOME, WORK, calendar_events=4)
    events, cut_off = await calendars.between(DAY, DAY)
    assert [e.id for e in events] == ["home 8", "work", "home 9", "home 10"]
    assert cut_off


@pytest.mark.parametrize("page_size", [250, 2])
async def test_a_list_that_just_fits_is_not_cut_off(make, google, page_size):
    google.page_size = page_size
    for hour in range(8, 13):
        add(google, f"{hour}", f"{hour:02}:00", f"{hour:02}:30")
    events, cut_off = await make(HOME, calendar_events=5).between(DAY, DAY)
    assert (len(events), cut_off) == (5, False)


async def test_a_range_that_is_too_long_names_the_limit(make, google):
    calendars = make(HOME, calendar_days=7)
    await calendars.between(DAY, date(2027, 1, 10))
    google.calls.clear()
    with pytest.raises(CalendarError, match="7 days"):
        await calendars.between(DAY, date(2027, 1, 11))
    with pytest.raises(CalendarError, match="before"):
        await calendars.between(DAY, date(2027, 1, 3))
    assert google.calls == []


@pytest.mark.parametrize("status", [403, 404])
async def test_a_closed_calendar_is_named_by_its_place_in_the_settings(calendars, google, status):
    google.calendar_error[WORK] = status
    with pytest.raises(CalendarClosed, match="calendar 2") as caught:
        await calendars.between(DAY, DAY)
    assert_says_how_to_share(caught.value)


def assert_says_how_to_share(error: CalendarClosed) -> None:
    assert BOT in str(error)
    assert "Make changes and see event details" in str(error)
    assert HOME not in str(error)
    assert WORK not in str(error)
    # A traceback would show Google's own error, which quotes the ID.
    assert error.__cause__ is None
    assert error.__suppress_context__ or error.__context__ is None


@pytest.mark.parametrize("reason", ["accessNotConfigured", "SERVICE_DISABLED"])
async def test_a_service_that_is_off_is_not_taken_for_a_missing_share(calendars, google, reason):
    google.errors = [http_error(403, reason)]
    with pytest.raises(CalendarClosed, match="switched on") as caught:
        await calendars.find(HOME, "e")
    assert "share" not in str(caught.value).lower()


# One event


async def test_an_event_is_found(calendars, google):
    add(google, "e", "14:00", "15:00", WORK, location="12 High Street")
    found = await calendars.find(WORK, "e")
    assert (found.calendar_id, found.id, found.place) == (WORK, "e", "12 High Street")


async def test_a_deleted_event_is_not_found(calendars, google):
    add_series(google)
    assert await calendars.find(HOME, "missing") is None
    google.cancel("s_20270104T080000Z")
    assert await calendars.find(HOME, "s_20270104T080000Z") is None
    google.events_by_id["gone"] = {"id": "gone", "status": "cancelled"}
    assert await calendars.find(HOME, "gone") is None


@pytest.mark.parametrize("status", [403, 404])
async def test_an_event_of_a_closed_calendar_is_not_taken_for_deleted(calendars, google, status):
    add(google, "e", "14:00", "15:00")
    google.calendar_error[HOME] = status
    with pytest.raises(CalendarClosed, match="calendar 1") as caught:
        await calendars.find(HOME, "e")
    assert_says_how_to_share(caught.value)


# Occurrences


async def test_occurrences_from_a_time_on(calendars, google):
    google.page_size = 2
    add_series(google)
    google.cancel("s_20270106T080000Z")
    series = await calendars.find(HOME, "s")
    since = datetime(2027, 1, 5, tzinfo=WARSAW)
    found, cut_off = await calendars.occurrences(series, since)
    assert not cut_off
    assert [e.id for e in found] == ["s_20270105T080000Z", "s_20270107T080000Z"]
    assert {e.series_id for e in found} == {"s"}

    found, _ = await calendars.occurrences(series, since, cancelled=True)
    assert [(e.start.day, e.cancelled) for e in found] == [(5, False), (6, True), (7, False)]


async def test_a_cancelled_occurrence_that_was_not_asked_for_is_left_out():
    google = FakeCalendar(cancelled={})
    add_series(google)
    google.moved["s_20270105T080000Z"] = dict(google._find("s_20270105T080000Z"))
    calendars = Calendars(google, [HOME], BOT, 15, WARSAW)
    series = await calendars.find(HOME, "s")
    found, _ = await calendars.occurrences(series, datetime(2027, 1, 4, tzinfo=WARSAW))
    assert [e.start.day for e in found] == [4, 6, 7]


@pytest.mark.parametrize("page_size", [250, 3, 2])
@pytest.mark.parametrize(("count", "cut"), [(2, False), (3, False), (4, True), (9, True)])
async def test_occurrences_say_whether_some_were_left_out(make, google, page_size, count, cut):
    google.page_size = page_size
    add_series(google, f"FREQ=DAILY;COUNT={count}")
    calendars = make(HOME, calendar_events=3)
    series = await calendars.find(HOME, "s")
    found, cut_off = await calendars.occurrences(series, datetime(2027, 1, 4, tzinfo=WARSAW))
    assert (len(found), cut_off) == (min(count, 3), cut)


async def test_a_series_without_an_end_is_not_read_to_the_last_page(make, google):
    google.page_size = 2
    add_series(google, "FREQ=WEEKLY")
    calendars = make(HOME, calendar_events=3)
    series = await calendars.find(HOME, "s")
    google.calls.clear()
    _, cut_off = await calendars.occurrences(series, datetime(2027, 1, 4, tzinfo=WARSAW))
    assert cut_off
    assert len(google.calls) == 2


async def test_a_deleted_series_has_no_occurrences(calendars, google):
    add_series(google)
    series = await calendars.find(HOME, "s")
    del google.events_by_id["s"]
    since = datetime(2027, 1, 4, tzinfo=WARSAW)
    assert await calendars.occurrences(series, since) == ([], False)
    google.calendar_error[HOME] = 404
    with pytest.raises(CalendarClosed):
        await calendars.occurrences(series, since)


# Trying again

BUSY = [
    (429, ""),
    (503, ""),
    (403, "rateLimitExceeded"),
    (403, "userRateLimitExceeded"),
]


@pytest.mark.parametrize(("status", "reason"), BUSY)
async def test_a_busy_google_is_tried_three_times(calendars, google, waits, status, reason):
    add(google, "e", "14:00", "15:00")
    google.errors = [http_error(status, reason) for _ in range(2)]
    assert (await calendars.find(HOME, "e")).id == "e"
    assert waits == [1, 2]


@pytest.mark.parametrize(("status", "reason"), BUSY)
async def test_it_gives_up_after_the_third_time(calendars, google, waits, status, reason):
    google.errors = [http_error(status, reason) for _ in range(3)]
    with pytest.raises(HttpError):
        await calendars.find(HOME, "e")
    assert len(google.calls) == 3
    assert waits == [1, 2]


async def test_a_refusal_is_not_tried_again(calendars, google, waits):
    google.errors = [http_error(403)]
    with pytest.raises(CalendarClosed):
        await calendars.find(HOME, "e")
    assert len(google.calls) == 1
    assert waits == []


@pytest.mark.parametrize("reason", ["quotaExceeded", "dailyLimitExceeded"])
async def test_a_used_up_quota_is_not_taken_for_a_missing_share(calendars, google, waits, reason):
    for read in (lambda: calendars.find(HOME, "e"), lambda: calendars.between(DAY, DAY)):
        google.errors = [http_error(403, reason)]
        with pytest.raises(HttpError):
            await read()
    assert waits == []


async def test_a_slow_google_is_given_up_without_a_second_try(google, waits):
    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    answer = threading.Event()
    google._in = lambda *_: answer.wait(5)
    calendars = Calendars(google, [HOME], BOT, 0.01, WARSAW, sleep=sleep)
    try:
        with pytest.raises(TimeoutError):
            await calendars.find(HOME, "e")
    finally:
        answer.set()
    assert google.calls == [("get", HOME)]
    assert waits == []


# Writing

LOST = [TimeoutError(HOME), ConnectionResetError(HOME), http_error(500), http_error(503)]


def body(**fields: Any) -> dict:
    times = {"start": {"date": "2027-01-04"}, "end": {"date": "2027-01-05"}}
    return {"summary": "Dentist"} | times | fields


async def found(calendars: Calendars, google: FakeCalendar, id: str = "e") -> Event:
    """An event as it was read, with nothing recorded yet."""
    event = await calendars.find(HOME, id)
    google.calls.clear()
    return event


def names(google: FakeCalendar) -> list[str]:
    return [name for name, _ in google.calls]


async def test_a_new_event_goes_in_the_first_calendar_without_emails(calendars, google):
    saved, event = await calendars.create("r1", body())
    assert (saved, event.title, event.calendar_id) == ("saved", "Dentist", HOME)
    assert len(event.id) == 32 and set(event.id) <= set("0123456789abcdef")
    assert google.calls == [("insert", HOME)]
    assert google.writes == [("insert", "none")]


async def test_the_same_key_makes_one_event(calendars, google):
    _, first = await calendars.create("r1", body())
    saved, second = await calendars.create("r1", body())
    assert (saved, second.id) == ("saved", first.id)
    _, other = await calendars.create("r2", body())
    assert other.id != first.id
    assert len(google.events_by_id) == 2


async def test_without_calendars_nothing_is_created(make, google):
    with pytest.raises(CalendarClosed, match=r"docs/features\.md"):
        await make().create("r1", body())
    assert google.calls == []


@pytest.mark.parametrize("error", LOST)
async def test_an_event_saved_without_an_answer_is_found(calendars, google, error):
    google.after["insert"] = [error]
    saved, event = await calendars.create("r1", body())
    assert (saved, event.title) == ("saved", "Dentist")
    assert names(google) == ["insert", "get"]


@pytest.mark.parametrize("error", LOST)
async def test_an_event_that_was_not_saved_is_tried_again_after_looking(calendars, google, error):
    google.before["insert"] = [error]
    saved, _ = await calendars.create("r1", body())
    assert saved == "saved"
    assert names(google) == ["insert", "get", "list", "insert"]
    assert len(google.events_by_id) == 1


async def test_a_new_event_is_unknown_if_looking_fails_too(calendars, google):
    google.after["insert"] = [TimeoutError()]
    google.before["get"] = [TimeoutError()]
    assert await calendars.create("r1", body()) == ("unknown", None)
    assert names(google) == ["insert", "get"]


async def test_a_new_event_is_unknown_if_google_never_answers(calendars, google):
    google.before["insert"] = [TimeoutError() for _ in range(3)]
    assert await calendars.create("r1", body()) == ("unknown", None)
    assert names(google).count("insert") == 3


async def test_an_id_of_a_deleted_event_is_not_used_again(calendars, google):
    _, first = await calendars.create("r1", body())
    google.events_by_id[first.id] = {"id": first.id, "status": "cancelled"}
    saved, second = await calendars.create("r1", body())
    assert saved == "saved" and second.id != first.id
    assert google.events_by_id[second.id]["summary"] == "Dentist"


async def test_an_id_that_is_taken_but_not_found_gives_no_second_event(calendars, google):
    """Google may not show an event yet that it has just saved."""
    google.before["insert"] = [http_error(409) for _ in range(3)]
    assert await calendars.create("r1", body()) == ("unknown", None)
    assert google.events_by_id == {}


async def test_only_the_change_is_sent(calendars, google):
    add(google, "e", "14:00", "15:00", location="Cafe")
    saved, event = await calendars.patch(await found(calendars, google), {"summary": "New"})
    assert (saved, event.title, event.place) == ("saved", "New", "Cafe")
    assert google.calls == [("patch", HOME)]
    assert google.writes == [("patch", "none")]


async def test_guests_are_told_only_if_asked(calendars, google):
    add(google, "e", "14:00", "15:00")
    await calendars.patch(await found(calendars, google), {"summary": "New"}, tell=True)
    assert await calendars.delete(await found(calendars, google), tell=True) == "saved"
    assert google.writes == [("patch", "all"), ("delete", "all")]


@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_an_event_changed_since_is_left_alone(calendars, google, name):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.events_by_id["e"]["etag"] = "newer"
    assert await write(calendars, name, event) == "changed_since"
    assert names(google) == [name, "get"]
    assert google.writes == []


@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_an_event_deleted_since_is_reported(calendars, google, name):
    """For a deletion, that is what was wanted."""
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    del google.events_by_id["e"]
    expected = "as_wanted" if name == "delete" else "changed_since"
    assert await write(calendars, name, event) == expected
    google.calendar_error[HOME] = 404
    with pytest.raises(CalendarClosed):
        await write(calendars, name, event)


def carry_out(google: FakeCalendar, name: str) -> None:
    """The write as it is saved when its answer doesn't reach us."""
    if name == "delete":
        del google.events_by_id["e"]
    else:
        google.events_by_id["e"] |= {"summary": "New", "etag": "newer"}


@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_a_write_that_was_sent_twice_is_recognised(calendars, google, name):
    """httplib2 sends a request again by itself, and then shows only the refusal of the second."""
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.before[name] = [lambda: carry_out(google, name)]
    assert await write(calendars, name, event) == "as_wanted"
    assert names(google).count(name) == 1


@pytest.mark.parametrize("name", ["patch", "delete"])
@pytest.mark.parametrize("looking", [TimeoutError(), http_error(400), http_error(403)])
async def test_a_refused_write_is_unknown_if_looking_fails(calendars, google, name, looking):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.events_by_id["e"]["etag"] = "newer"
    google.before["get"] = [looking]
    assert await write(calendars, name, event) == "unknown"
    assert names(google) == [name, "get"]


async def write(calendars: Calendars, name: str, event: Event) -> str:
    if name == "delete":
        return await calendars.delete(event)
    return (await calendars.patch(event, {"summary": "New"}))[0]


@pytest.mark.parametrize("error", LOST)
@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_a_write_saved_without_an_answer_is_not_repeated(calendars, google, name, error):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.after[name] = [error]
    assert await write(calendars, name, event) == "as_wanted"
    assert names(google).count(name) == 1
    assert len(google.writes) == 1


@pytest.mark.parametrize("error", LOST)
@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_a_write_that_was_not_saved_is_tried_again(calendars, google, name, error):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.before[name] = [error]
    assert await write(calendars, name, event) == "saved"
    assert names(google) == [name, "get", name]
    assert len(google.writes) == 1


@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_a_write_that_lands_late_is_recognised(calendars, google, name):
    """The first try is carried out only after it was looked for, so the second is refused."""
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)

    google.before[name] = [TimeoutError(), lambda: carry_out(google, name)]
    assert await write(calendars, name, event) == "as_wanted"
    assert names(google).count(name) == 2
    assert google.writes == []


@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_a_lost_write_to_an_event_changed_since_is_unknown(calendars, google, name):
    """Ours may have been saved before the other change."""
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.before[name] = [TimeoutError()]
    google.events_by_id["e"] |= {"summary": "Someone else's", "etag": "newer"}
    assert await write(calendars, name, event) == "unknown"
    assert names(google) == [name, "get"]


@pytest.mark.parametrize("name", ["patch", "delete"])
@pytest.mark.parametrize("looking", [TimeoutError(), http_error(400)])
async def test_a_write_is_unknown_if_looking_fails_too(calendars, google, name, looking):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.after[name], google.before["get"] = [TimeoutError()], [looking]
    assert await write(calendars, name, event) == "unknown"
    assert names(google) == [name, "get"]


@pytest.mark.parametrize("name", ["patch", "delete"])
async def test_a_lost_write_stays_unknown_when_the_next_try_is_refused(calendars, google, name):
    """The first try can still be carried out."""
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.before[name] = [TimeoutError(), http_error(403, "quotaExceeded")]
    assert await write(calendars, name, event) == "unknown"


@pytest.mark.parametrize("name", ["patch", "delete"])
@pytest.mark.parametrize(("status", "reason"), [(s, r) for s, r in BUSY if s < 500])
async def test_too_many_requests_save_nothing_and_raise(calendars, google, name, status, reason):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.before[name] = [http_error(status, reason) for _ in range(3)]
    with pytest.raises(HttpError):
        await write(calendars, name, event)
    assert names(google).count(name) == 3
    assert google.writes == []


@pytest.mark.parametrize("name", ["insert", "patch", "delete"])
@pytest.mark.parametrize("status", [500, 503, 504])
async def test_a_write_is_unknown_if_google_keeps_failing(calendars, google, name, status):
    """It can still be carried out later."""
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.before[name] = [http_error(status) for _ in range(3)]
    if name == "insert":
        assert await calendars.create("r1", body()) == ("unknown", None)
    else:
        assert await write(calendars, name, event) == "unknown"
    assert names(google).count(name) == 3
    assert google.writes == []


@pytest.mark.parametrize("reason", ["quotaExceeded", "dailyLimitExceeded"])
async def test_a_used_up_quota_saves_nothing_and_is_not_tried_again(calendars, google, reason):
    google.before["insert"] = [http_error(403, reason)]
    with pytest.raises(HttpError):
        await calendars.create("r1", body())
    assert google.calls == [("insert", HOME)]


@pytest.mark.parametrize("status", [403, 404])
async def test_a_write_to_a_closed_calendar_says_how_to_share(calendars, google, status):
    add(google, "e", "14:00", "15:00")
    event = await found(calendars, google)
    google.calendar_error[HOME] = status
    for attempt in (
        lambda: calendars.create("r1", body()),
        lambda: calendars.patch(event, {"summary": "New"}),
        lambda: calendars.delete(event),
    ):
        with pytest.raises(CalendarClosed) as caught:
            await attempt()
        assert_says_how_to_share(caught.value)


async def test_an_unlisted_calendar_is_never_written_to(calendars, google):
    add(google, "e", "14:00", "15:00", "other")
    event = from_google("other", google.events_by_id["e"])
    for name in ("patch", "delete"):
        with pytest.raises(CalendarClosed):
            await write(calendars, name, event)
    assert google.calls == []


async def test_one_occurrence_can_be_changed_and_deleted(calendars, google):
    add_series(google)
    changed, deleted = "s_20270105T080000Z", "s_20270106T080000Z"
    await calendars.patch(await calendars.find(HOME, changed), {"summary": "New"})
    assert await calendars.delete(await calendars.find(HOME, deleted)) == "saved"
    listed, _ = await calendars.between(DAY, date(2027, 1, 7))
    assert [e.title for e in listed] == ["s", "New", "s"]


# The name of a calendar


async def test_a_calendar_has_its_name(calendars, google):
    google.names[WORK] = " Work "
    assert await calendars.name(WORK) == "Work"
    assert google.calls == [("list", WORK)]


@pytest.mark.parametrize("name", [WORK, WORK.upper(), "Ada <ada@example.com>", "", " "])
async def test_a_name_that_is_an_address_is_not_shown(calendars, google, name):
    """Google names a person's own calendar after their address, which is its ID."""
    google.names[WORK] = name
    assert await calendars.name(WORK) == "calendar 2"


@pytest.mark.parametrize("error", [TimeoutError(WORK), http_error(400, WORK), http_error(404)])
async def test_a_name_that_cannot_be_read_is_a_number(calendars, google, caplog, error):
    google.errors = [error] * 2
    with caplog.at_level(logging.DEBUG):
        assert await calendars.name(WORK) == "calendar 2"
    assert WORK not in caplog.text


async def test_an_unlisted_calendar_has_no_name(calendars, google):
    with pytest.raises(CalendarClosed):
        await calendars.name("other@example.com")
    assert google.calls == []


# After a tap on Confirm or Delete

GUEST = {"attendees": [{"email": "bob@example.com"}]}
NEW = {"summary": "Doctor"}


@pytest.fixture
def ask(calendars, google):
    """A request about an event as it is now. `add` it first."""

    async def ask(action: str, id: str = "e", **fields: Any) -> PendingEvent:
        event, series = await calendars.find_with_series(HOME, id)
        google.calls.clear()
        body = NEW if action == "change" else {}
        later = datetime(2027, 1, 4, tzinfo=UTC)
        request = PendingEvent(
            "b1", action, "this", HOME, id, version(event, series), "Dentist", body,
            event.has_guests, later,
        )  # fmt: skip
        return replace(request, **fields)

    return ask


def dentist(google: FakeCalendar, **fields: Any) -> None:
    add(google, "e", "14:00", "15:00", summary="Dentist", **fields)


async def test_a_change_is_carried_out_and_the_guests_emailed(calendars, google, ask):
    dentist(google, **GUEST)
    text = await calendars.carry_out(await ask("change"))
    assert text == "Changed Doctor, 2027-01-04 14:00-15:00. I asked Google to email the guests."
    assert google.writes == [("patch", "all")]
    assert google.events_by_id["e"]["summary"] == "Doctor"


@pytest.mark.parametrize(("fields", "told"), [({}, "none"), (GUEST, "all")])
async def test_a_deletion_emails_only_guests(calendars, google, ask, fields, told):
    dentist(google, **fields)
    text = await calendars.carry_out(await ask("delete"))
    assert text.startswith("Deleted Dentist, 2027-01-04 14:00-15:00.")
    assert ("email" in text) == bool(fields)
    assert google.writes == [("delete", told)] and google.events_by_id == {}


@pytest.mark.parametrize("action", ["change", "delete"])
@pytest.mark.parametrize(
    "since", [{"summary": "Other"}, {"attendees": [{"email": "ada@example.com"}]}]
)
async def test_nothing_is_done_to_an_event_changed_since(calendars, google, ask, action, since):
    dentist(google, **GUEST)
    request = await ask(action)
    google.events_by_id["e"] |= since | {"etag": "newer"}
    text = await calendars.carry_out(request)
    assert "changed since" in text and "Nothing was" in text and "email" not in text
    assert google.writes == []


@pytest.mark.parametrize("action", ["change", "delete"])
async def test_nothing_is_done_to_an_event_changed_while_it_is_saved(
    calendars, google, ask, action
):
    """The fresh etag is sent, so Google refuses it."""
    dentist(google, **GUEST)
    request = await ask(action)
    name = "patch" if action == "change" else "delete"
    google.before[name] = [lambda: google.events_by_id["e"].update(etag="newer")]
    text = await calendars.carry_out(request)
    assert "changed since" in text and "Nothing was" in text and google.writes == []


async def test_nothing_is_done_to_an_occurrence_whose_series_changed(calendars, google, ask):
    add_series(google)
    request = await ask("delete", "s_20270105T080000Z")
    google.events_by_id["s"]["etag"] = "newer"
    assert "changed since" in await calendars.carry_out(request)
    assert google.writes == []


async def test_one_occurrence_is_deleted_alone(calendars, google, ask):
    add_series(google)
    await calendars.carry_out(await ask("delete", "s_20270105T080000Z"))
    assert len(await ids(calendars, DAY, date(2027, 1, 7))) == 3


async def test_an_event_that_became_read_only_is_left_alone(calendars, google, ask):
    """It is checked again, and not only its version."""
    dentist(google)
    request = await ask("delete")
    google.events_by_id["e"]["organizer"] = {"email": WORK}
    text = await calendars.carry_out(request)
    assert "calendar 2" in text and "Nothing was deleted" in text and WORK not in text
    assert google.writes == []


async def test_an_event_already_gone_is_not_said_to_be_deleted_now(calendars, google, ask):
    dentist(google, **GUEST)
    delete, change = await ask("delete"), await ask("change")
    google.events_by_id.clear()
    text = await calendars.carry_out(delete)
    assert "already gone" in text and "email" not in text
    text = await calendars.carry_out(change)
    assert "Nothing was changed" in text and "email" not in text
    assert google.writes == []


@pytest.mark.parametrize("action", ["change", "delete"])
@pytest.mark.parametrize("error", [TimeoutError(HOME), http_error(400, HOME)])
async def test_a_failure_to_read_the_event_can_be_tried_again(
    calendars, google, ask, action, error, caplog
):
    dentist(google)
    request = await ask(action)
    google.before["get"] = [error]
    with caplog.at_level(logging.DEBUG), pytest.raises(TryAgain) as caught:
        await calendars.carry_out(request)
    assert "Nothing was" in str(caught.value)
    assert type(error).__name__ in caplog.text
    assert HOME not in str(caught.value) + caplog.text and "Dentist" not in caplog.text
    assert google.writes == []


@pytest.mark.parametrize("action", ["change", "delete"])
@pytest.mark.parametrize(
    ("status", "reason"), [(429, ""), (403, "rateLimitExceeded"), (403, "quotaExceeded")]
)
async def test_too_many_requests_can_be_tried_again(calendars, google, ask, action, status, reason):
    dentist(google, **GUEST)
    request = await ask(action)
    name = "patch" if action == "change" else "delete"
    google.before[name] = [http_error(status, reason) for _ in range(3)]
    with pytest.raises(TryAgain, match="Nothing was"):
        await calendars.carry_out(request)
    assert google.writes == []


@pytest.mark.parametrize("name", ["get", "delete"])
async def test_a_closed_calendar_says_how_to_share_it(calendars, google, ask, name):
    dentist(google)
    request = await ask("delete")
    google.before[name] = [http_error(403)]
    text = await calendars.carry_out(request)
    assert BOT in text and "Nothing was deleted" in text and HOME not in text


async def test_a_calendar_taken_out_of_the_settings_is_not_touched(make, google, ask):
    dentist(google)
    request = await ask("delete")
    text = await make(WORK).carry_out(request)
    assert "settings" in text and "Nothing was deleted" in text and google.calls == []


async def test_another_refusal_says_that_nothing_was_done(calendars, google, ask, caplog):
    dentist(google)
    request = await ask("change")
    google.before["patch"] = [http_error(400, HOME)]
    text = await calendars.carry_out(request)
    assert "refused" in text and "Nothing was changed" in text
    assert "HttpError 400" in caplog.text and HOME not in text + caplog.text


@pytest.mark.parametrize("action", ["change", "delete"])
@pytest.mark.parametrize("fields", [{}, GUEST])
async def test_an_unknown_result_is_said_to_be_unknown(calendars, google, ask, action, fields):
    dentist(google, **fields)
    request = await ask(action)
    name = "patch" if action == "change" else "delete"
    google.before[name] = [http_error(503) for _ in range(3)]
    text = await calendars.carry_out(request)
    assert "couldn't confirm" in text and "check the calendar" in text
    assert "Nothing was" not in text
    assert ("may have been emailed" in text) == bool(fields)


def done_by_someone_else(google: FakeCalendar, action: str) -> None:
    if action == "delete":
        google.events_by_id.clear()
    else:
        google.events_by_id["e"] |= NEW | {"etag": "newer"}


SEEN = {
    "change": "The change to Dentist is in the calendar.",
    "delete": "Dentist is gone from the calendar.",
}
NOT_SURE = " I couldn't confirm whether the guests were emailed."


@pytest.mark.parametrize("action", ["change", "delete"])
@pytest.mark.parametrize(("fields", "emails"), [({}, ""), (GUEST, NOT_SURE)])
async def test_the_same_done_by_someone_else_is_not_claimed(
    calendars, google, ask, action, fields, emails
):
    """Google refuses our write, so it emailed nobody for us."""
    dentist(google, **fields)
    request = await ask(action)
    name = "patch" if action == "change" else "delete"
    google.before[name] = [lambda: done_by_someone_else(google, action)]
    assert await calendars.carry_out(request) == SEEN[action] + emails
    assert google.writes == []


@pytest.mark.parametrize("action", ["change", "delete"])
@pytest.mark.parametrize("error", LOST)
@pytest.mark.parametrize(("fields", "emails"), [({}, ""), (GUEST, NOT_SURE)])
async def test_a_lost_answer_leaves_the_emails_unconfirmed(
    calendars, google, ask, action, error, fields, emails
):
    dentist(google, **fields)
    request = await ask(action)
    google.after["patch" if action == "change" else "delete"] = [error]
    assert await calendars.carry_out(request) == SEEN[action] + emails
    assert len(google.writes) == 1


# After a tap that was cut off


@pytest.mark.parametrize("fields", [{}, GUEST])
async def test_a_cut_off_deletion_is_told_by_the_event(calendars, google, ask, fields):
    dentist(google, **fields)
    request = await ask("delete")
    text = await calendars.outcome(request)
    assert "was not deleted" in text and "email" not in text

    google.events_by_id["e"]["etag"] = "newer"
    text = await calendars.outcome(request)
    assert "couldn't confirm" in text and "check the calendar" in text
    assert ("may have been emailed" in text) == bool(fields)

    google.events_by_id.clear()
    text = await calendars.outcome(request)
    assert text == SEEN["delete"] + (NOT_SURE if fields else "")
    assert google.writes == []


async def test_a_cut_off_change_is_told_by_the_event(calendars, google, ask):
    dentist(google, **GUEST)
    request = await ask("change")
    text = await calendars.outcome(request)
    assert "Dentist was not changed" in text and "email" not in text

    google.events_by_id["e"]["etag"] = "newer"
    assert "couldn't confirm" in await calendars.outcome(request)

    google.events_by_id["e"]["summary"] = "Doctor"
    text = await calendars.outcome(request)
    assert text == SEEN["change"] + NOT_SURE

    google.events_by_id.clear()
    assert "couldn't confirm" in await calendars.outcome(request)


@pytest.mark.parametrize("error", [TimeoutError(HOME), http_error(403, HOME)])
async def test_a_cut_off_tap_is_unknown_if_the_event_cannot_be_read(
    calendars, google, ask, error, caplog
):
    dentist(google)
    request = await ask("delete")
    google.before["get"] = [error]
    text = await calendars.outcome(request)
    assert "couldn't confirm" in text and HOME not in text + caplog.text


# The fake itself


@pytest.mark.parametrize("name", ["get", "patch", "delete", "instances"])
@pytest.mark.parametrize("id", ["s", "s_20270104T080000Z", "new"])
def test_the_fake_finds_an_event_only_in_its_own_calendar(google, name, id):
    add_series(google)
    body = {"id": "new", "start": {"date": "2027-01-04"}, "end": {"date": "2027-01-05"}}
    google.insert(calendarId=HOME, body=body, sendUpdates="none").execute()
    google.writes.clear()
    options = {"patch": {"body": {}, "sendUpdates": "none"}, "delete": {"sendUpdates": "none"}}
    request = getattr(google, name)(calendarId=WORK, eventId=id, **options.get(name, {}))
    with pytest.raises(HttpError) as caught:
        request.execute()
    assert caught.value.status_code == 404
    assert google.writes == []
    listed = google.list(calendarId=WORK).execute()["items"]
    assert listed == []


# Looking at the events that reminders are about


def link(id: str = "", **fields: Any) -> EventLink:
    """To one event, or to every occurrence of a daily series from 4 January at 14:00."""
    if not id:
        fields = {"every": True} | fields
    if not id or id.startswith("s_"):
        start = datetime(2027, 1, 4, 14, tzinfo=WARSAW).isoformat()
        fields = {"series_id": "s", "series_start": start, "series_zone": "Europe/Warsaw"} | fields
    return EventLink(HOME, id, **({"minutes_before": 30} | fields))


def daily(google: FakeCalendar, rule: str = "FREQ=DAILY", id: str = "s", hour: int = 14) -> None:
    google.add(HOME, id, "2027-01-04", "2027-01-05", recurrence=[f"RRULE:{rule}"])
    for name, at in (("start", hour), ("end", hour + 1)):
        start = datetime(2027, 1, 4, at, tzinfo=WARSAW).isoformat()
        google.events_by_id[id][name] = {"dateTime": start, "timeZone": "Europe/Warsaw"}


LOOK_AT = datetime(2027, 1, 4, 9, tzinfo=WARSAW)
FOURTH, FIFTH = "s_20270104T130000Z", "s_20270105T130000Z"
FIFTH_AT = datetime(2027, 1, 5, 14, tzinfo=WARSAW).isoformat()


async def test_a_look_at_one_event(calendars, google):
    add(google, "e", "14:00", "15:00")
    looked = await calendars.look(link("e"), LOOK_AT)
    assert ([e.id for e in looked.events], looked.series) == (["e"], [])
    del google.events_by_id["e"]
    assert (await calendars.look(link("e"), LOOK_AT)).events == []


async def test_a_look_finds_an_event_whose_series_moved_by_an_hour(calendars, google):
    daily(google, hour=15)
    google.old[FIFTH] = {
        "id": FIFTH,
        "recurringEventId": "s",
        "status": "cancelled",
        "originalStartTime": {"dateTime": FIFTH_AT},
    }
    assert await calendars.find(HOME, FIFTH) is None
    looked = await calendars.look(link(FIFTH, original_start=FIFTH_AT), LOOK_AT)
    assert [e.id for e in looked.events] == ["s_20270105T140000Z"]
    assert [e.id for e in looked.series] == ["s"]


async def test_a_look_finds_nothing_if_the_event_or_its_series_is_gone(calendars, google):
    daily(google)
    google.cancel(FIFTH)
    looked = await calendars.look(link(FIFTH, original_start=FIFTH_AT), LOOK_AT)
    assert looked.events == [] and len(looked.series) == 1
    del google.events_by_id["s"]
    looked = await calendars.look(link(FIFTH, original_start=FIFTH_AT), LOOK_AT)
    assert (looked.events, looked.series) == ([], [])


async def test_a_look_finds_an_event_by_its_planned_start_if_not_by_its_id(calendars, google):
    """Google promises the filter, but not how it makes the IDs."""
    daily(google)
    occurrences = google._occurrences

    def renamed(id: str) -> list[dict]:
        return [e | {"id": f"x{e['id']}"} for e in occurrences(id)]

    google._occurrences = renamed
    looked = await calendars.look(link(FIFTH, original_start=FIFTH_AT), LOOK_AT)
    assert [e.id for e in looked.events] == [f"x{FIFTH}"]


async def test_a_look_at_every_event_reaches_the_first_one_to_remind_of(calendars, google):
    daily(google)
    looked = await calendars.look(link(), LOOK_AT)
    assert FOURTH in [e.id for e in looked.events] and len(looked.events) < 15
    ahead = link(minutes_before=None, days_before=40, at=time(9))
    looked = await calendars.look(ahead, LOOK_AT)
    assert looked.events[-1].start.date() >= date(2027, 2, 14)


@pytest.mark.parametrize("rule", ["FREQ=MONTHLY", "FREQ=YEARLY", "FREQ=MONTHLY;COUNT=2"])
async def test_a_look_reaches_an_event_far_ahead(calendars, google, rule):
    daily(google, rule)
    looked = await calendars.look(link(), datetime(2027, 1, 5, 9, tzinfo=WARSAW))
    assert looked.events


async def test_a_look_at_every_event_includes_those_since_the_last_one(calendars, google):
    daily(google)
    later = datetime(2027, 1, 7, 9, tzinfo=WARSAW)
    ids = [e.id for e in (await calendars.look(link(looked_at=LOOK_AT), later)).events]
    assert {FOURTH, FIFTH} <= set(ids)
    assert FOURTH not in [e.id for e in (await calendars.look(link(), later)).events]


async def test_a_look_finds_an_announced_event_moved_far_away(calendars, google):
    daily(google)
    google.moved[FOURTH] = google._find(FOURTH) | {
        "start": {"dateTime": "2027-03-01T14:00:00+01:00"},
        "end": {"dateTime": "2027-03-01T15:00:00+01:00"},
    }
    announced = {"2027-01-04T14:00:00": LOOK_AT}
    looked = await calendars.look(link(announced=announced), LOOK_AT)
    assert FOURTH in [e.id for e in looked.events]


async def test_a_look_covers_a_series_that_was_split_off(calendars, google):
    daily(google, "FREQ=DAILY;UNTIL=20270105T125959Z")
    daily(google, "FREQ=DAILY", "n", 16)
    looked = await calendars.look(link(split_off={"n": "2027-01-05T14:00:00"}), LOOK_AT)
    assert {e.series_id for e in looked.events} == {"s", "n"}
    assert [e.id for e in looked.series] == ["s", "n"]


async def test_a_look_at_a_series_that_no_longer_repeats(calendars, google):
    daily(google)
    del google.events_by_id["s"]["recurrence"]
    [event] = (await calendars.look(link(), LOOK_AT)).events
    assert (event.series_id, event.rule) == ("s", ())
    assert original_start(event) == datetime(2027, 1, 4, 14, tzinfo=WARSAW)


@pytest.mark.parametrize("name", ["get", "instances"])
@pytest.mark.parametrize("error", [http_error(500), TimeoutError()])
async def test_a_look_raises_if_anything_was_not_read(make, google, name, error):
    daily(google)
    google._fail_on, google._error = name, error
    with pytest.raises(type(error)):
        await make(HOME).look(link(), LOOK_AT)


async def test_a_look_at_a_closed_calendar(calendars, google):
    daily(google)
    google.calendar_error[HOME] = 403
    for id in (link(), link(FIFTH, original_start=FIFTH_AT), link("e")):
        with pytest.raises(CalendarClosed):
            await calendars.look(id, LOOK_AT)
    with pytest.raises(CalendarClosed):
        await calendars.look(replace(link(), calendar_id="other"), LOOK_AT)


async def test_a_look_raises_if_the_list_may_be_incomplete(calendars, google, monkeypatch):
    daily(google)
    monkeypatch.setattr("assistant.calendars.LOOK_LIMIT", 3)
    with pytest.raises(CalendarError, match="all events"):
        await calendars.look(link(), LOOK_AT)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(403, "rateLimitExceeded"), True),
        (http_error(403, "quotaExceeded"), True),
        (http_error(429), True),
        (http_error(503), True),
        (TimeoutError(), True),
        (ConnectionResetError(), True),
        (http_error(403), False),
        (http_error(400), False),
        (ValueError(), False),
    ],
)
def test_which_errors_are_temporary(error, expected):
    assert may_answer_later(error) is expected
