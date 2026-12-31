import threading
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from googleapiclient.errors import HttpError

from assistant.calendars import CalendarClosed, CalendarError, Calendars
from assistant.config import Limits
from assistant.events import from_google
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
