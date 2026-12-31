"""scripts/calendar_access_test.py, on a calendar in memory."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from calendar_access_test import GUEST_TITLE, TITLE, Finding, _Calendar, check, check_guest, show
from push_secrets import ScriptError

from tests.fakes import http_error


class Request:
    def __init__(self, action: Callable[[dict], Any]) -> None:
        self.headers: dict[str, str] = {}
        self._action = action

    def execute(self) -> Any:
        return self._action(self.headers)


class FakeCalendar:
    """Weekly series only. A moved series gives its occurrences new IDs, as Google may do."""

    def __init__(
        self,
        events: list[dict] | None = None,
        refuse: int = 0,
        fail_on: str = "",
        error: Exception | None = None,
        ignores_etags: bool = False,
        role: str = "writer",
        cancelled: dict | None = None,
    ) -> None:
        self.events_by_id = {e["id"]: {"etag": "0", **e} for e in events or []}
        self.moved: dict[str, dict] = {}  # occurrences changed by hand
        self.writes: list[tuple[str, str]] = []  # what was done, and who was to be told
        self._refuse, self._fail_on, self._error = refuse, fail_on, error
        self._ignores_etags = ignores_etags
        self._version = 0
        self._role = role
        self._cancelled = cancelled  # listed with every series, as Google may do

    def events(self) -> FakeCalendar:
        return self

    def list(self, *, calendarId: str, **_: Any) -> Request:
        return self._request("list", lambda _: self._listed())

    def _listed(self) -> dict:
        return {"accessRole": self._role, "items": [*self.events_by_id.values()]}

    def get(self, *, calendarId: str, eventId: str) -> Request:
        return self._request("get", lambda _: dict(self._find(eventId)))

    def insert(self, *, calendarId: str, body: dict, sendUpdates: str) -> Request:
        def insert(_: dict) -> dict:
            if body["id"] in self.events_by_id:
                raise http_error(409)
            self.events_by_id[body["id"]] = {**body, "status": "confirmed"}
            return self._saved("insert", sendUpdates, self.events_by_id[body["id"]])

        return self._request("insert", insert)

    def patch(self, *, calendarId: str, eventId: str, body: dict, sendUpdates: str) -> Request:
        def patch(headers: dict) -> dict:
            event = self._find(eventId)
            self._check_etag(headers, event)
            event = event | body
            (self.events_by_id if eventId in self.events_by_id else self.moved)[eventId] = event
            return self._saved("patch", sendUpdates, event)

        return self._request("patch", patch)

    def delete(self, *, calendarId: str, eventId: str, sendUpdates: str) -> Request:
        def delete(headers: dict) -> str:
            self._check_etag(headers, self._find(eventId))
            del self.events_by_id[eventId]
            self.writes.append(("delete", sendUpdates))
            return ""

        return self._request("delete", delete)

    def instances(self, *, calendarId: str, eventId: str, **_: Any) -> Request:
        return self._request("instances", lambda _: self._with_cancelled(eventId))

    def _with_cancelled(self, id: str) -> dict:
        extra = []
        if self._cancelled is not None:
            # Google promises only these fields for a cancelled occurrence.
            for occurrence in self.moved.values():
                kept = {k: occurrence[k] for k in ("id", "recurringEventId", "originalStartTime")}
                extra.append(kept | {"status": "cancelled"} | self._cancelled)
        listed = {event["id"] for event in extra}
        return {"items": [e for e in self._occurrences(id) if e["id"] not in listed] + extra}

    def _request(self, name: str, action: Callable[[dict], Any]) -> Request:
        def run(headers: dict) -> Any:
            if self._refuse:
                raise http_error(self._refuse)
            if name == self._fail_on:
                raise self._error or http_error(500)
            return action(headers)

        return Request(run)

    def _check_etag(self, headers: dict, event: dict) -> None:
        if not self._ignores_etags and headers.get("If-Match", event["etag"]) != event["etag"]:
            raise http_error(412)

    def _saved(self, name: str, told: str, event: dict) -> dict:
        self._version += 1
        event["etag"] = str(self._version)
        self.writes.append((name, told))
        return dict(event)

    def _find(self, id: str) -> dict:
        if id in self.events_by_id:
            return self.events_by_id[id]
        for occurrence in self._occurrences(id.partition("_")[0]):
            if occurrence["id"] == id:
                return occurrence
        raise http_error(404)

    def _occurrences(self, id: str) -> list[dict]:
        if id not in self.events_by_id:
            return []
        series = self.events_by_id[id]
        rule = dict(p.split("=") for p in series["recurrence"][0].removeprefix("RRULE:").split(";"))
        first = datetime.fromisoformat(series["start"]["dateTime"])
        found = []
        for week in range(int(rule.get("COUNT", 52))):
            start = first + timedelta(weeks=week)
            stamp = f"{start:%Y%m%dT%H%M%SZ}"
            if stamp > rule.get("UNTIL", "9"):
                break
            at = {"dateTime": start.isoformat(), "timeZone": "UTC"}
            occurrence = {"id": f"{id}_{stamp}", "status": "confirmed", "start": at, "etag": "0"}
            occurrence |= {"recurringEventId": id, "originalStartTime": at}
            found.append(self.moved.get(occurrence["id"], occurrence))
        return found


def _raise(error: Exception) -> None:
    raise error


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("calendar_access_test.sleep", lambda _: None, raising=False)


def answers(findings: list[Finding]) -> dict[str, str]:
    return {f.question: f.answer for f in findings}


def test_a_calendar_with_events_is_left_alone():
    calendar = FakeCalendar(events=[{"id": "a", "summary": "Mine"}])
    with pytest.raises(ScriptError, match="not empty"):
        check(calendar, "test")
    assert calendar.writes == []


@pytest.mark.parametrize("status", [403, 404])
def test_a_calendar_that_is_not_shared_is_explained(status):
    with pytest.raises(ScriptError, match="Share the calendar"):
        check(FakeCalendar(refuse=status), "test")


def test_a_service_that_is_off_is_not_taken_for_a_missing_share():
    off = http_error(403)
    off.content = b'{"error": {"errors": [{"reason": "accessNotConfigured"}]}}'
    with pytest.raises(ScriptError, match="switched on"):
        check(FakeCalendar(fail_on="list", error=off), "test")


@pytest.mark.parametrize("role", ["reader", "writerWithoutPrivateAccess", "freeBusyReader"])
def test_the_wrong_permission_is_explained(role):
    calendar = FakeCalendar(role=role)
    with pytest.raises(ScriptError, match="Make changes and see event details"):
        check(calendar, "test")
    assert calendar.writes == []


def test_cancelled_events_do_not_count():
    gone = {"id": "old", "status": "cancelled"}
    assert len(check(FakeCalendar(events=[gone]), "test")) == 7
    assert len(check_guest(FakeCalendar(events=[gone, GUEST_EVENT]), "test")) == 3


@pytest.mark.parametrize("extra", [{}, {"start": {"dateTime": "2027-02-01T14:00:00+00:00"}}])
def test_a_cancelled_occurrence_is_not_taken_for_a_live_one(extra):
    found = answers(check(FakeCalendar(cancelled=extra), "test"))
    assert found["And to one moved by hand when its series is split?"].startswith("it is gone")
    assert found["And to one that was moved by hand before?"] in (
        "it is gone",
        "it went back to the series' time",
    )


def test_errors_never_quote_the_calendar():
    with pytest.raises(ScriptError) as caught:
        check(FakeCalendar(refuse=404), "secret-calendar-id")
    assert "secret-calendar-id" not in str(caught.value)


def test_everything_is_answered_and_nothing_is_left_behind():
    calendar = FakeCalendar()
    findings = check(calendar, "test")
    assert all(f.ok for f in findings)
    assert calendar.events_by_id == {}
    assert {told for _, told in calendar.writes} == {"none"}
    assert list(answers(findings).values()) == [
        "yes",
        "yes",
        "yes",
        "refused with status 409",
        "not listed under its old ID; the old ID gives status 404",
        "it went back to the series' time",
        "it is gone (status 404)",
    ]


def test_everything_it_made_is_deleted_even_after_a_failure():
    calendar = FakeCalendar(fail_on="patch")
    check(calendar, "test")
    assert calendar.events_by_id == {}


def test_a_broken_connection_keeps_the_answers_so_far():
    calendar = FakeCalendar(fail_on="instances", error=TimeoutError())
    found = list(answers(check(calendar, "test")).values())
    assert found == ["yes", "yes", "yes", "refused with status 409"] + (
        ["couldn't tell (TimeoutError)"] * 3
    )
    assert calendar.events_by_id == {}


def test_events_that_cannot_be_deleted_are_named(capsys):
    findings = check(FakeCalendar(fail_on="delete"), "test")
    assert not all(f.ok for f in findings)
    said = capsys.readouterr().err
    assert TITLE in said
    assert "status 500" in said


@pytest.mark.parametrize("error", [http_error(403), http_error(503), TimeoutError()])
def test_a_deletion_that_fails_once_is_tried_again(error, capsys):
    calendar = FakeCalendar()
    delete, tries = calendar.delete, []

    def fails_once(**request: Any) -> Request:
        tries.append(request["eventId"])
        if len(tries) == 1:
            return Request(lambda _: _raise(error))
        return delete(**request)

    calendar.delete = fails_once
    events = _Calendar(calendar, "test")
    events.make(datetime(2027, 1, 4, 9, tzinfo=UTC))
    events.clean_up()
    assert len(tries) == 2
    assert calendar.events_by_id == {}
    assert capsys.readouterr().err == ""


def test_a_failed_change_means_the_feature_cannot_work():
    assert not all(f.ok for f in check(FakeCalendar(fail_on="patch"), "test"))


def test_an_ignored_if_match_is_only_reported():
    findings = check(FakeCalendar(ignores_etags=True), "test")
    assert all(f.ok for f in findings)
    assert [f.answer for f in findings if "If-Match" in f.question] == ["no", "no"]


GUEST_EVENT = {
    "id": "g",
    "summary": GUEST_TITLE,
    "organizer": {"self": True},
    "attendees": [{"email": "ada@example.com"}],
}


@pytest.mark.parametrize(
    "events",
    [
        [],
        [{"id": "a", "summary": "Mine"}],
        [GUEST_EVENT, {"id": "a", "summary": "Mine"}],
        [{"id": "g", "summary": GUEST_TITLE}],  # without a guest
    ],
)
def test_guest_check_touches_only_the_event_made_for_it(events):
    calendar = FakeCalendar(events=events)
    with pytest.raises(ScriptError, match=GUEST_TITLE):
        check_guest(calendar, "test")
    assert calendar.writes == []


def test_guest_check_tells_the_guest():
    calendar = FakeCalendar(events=[GUEST_EVENT])
    assert list(answers(check_guest(calendar, "test")).values()) == ["yes", "yes", "yes"]
    assert calendar.writes == [("patch", "all"), ("delete", "all")]


def test_a_refused_guest_change_is_only_reported():
    findings = check_guest(FakeCalendar(events=[GUEST_EVENT], fail_on="patch"), "test")
    assert all(f.ok for f in findings)
    assert "no (status 500)" in answers(findings).values()


def test_the_result_says_whether_the_feature_can_work(capsys):
    assert show([Finding("Can it?", "yes")]) == 0
    assert show([Finding("Can it?", "no", ok=False)]) == 1
    assert "Can it? yes" in capsys.readouterr().out
