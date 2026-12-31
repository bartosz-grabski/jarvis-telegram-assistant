"""scripts/calendar_access_test.py, on a calendar in memory."""

from datetime import UTC, datetime
from typing import Any

import pytest
from calendar_access_test import GUEST_TITLE, TITLE, Finding, _Calendar, check, check_guest, show
from push_secrets import ScriptError

from tests.fakes import FakeCalendar, FakeCalendarRequest, http_error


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
        "not listed under its old ID; the old ID gives status cancelled",
        "it went back to the series' time",
        "it is gone (status cancelled)",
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

    def fails_once(**request: Any) -> FakeCalendarRequest:
        tries.append(request["eventId"])
        if len(tries) == 1:
            return FakeCalendarRequest(lambda _: _raise(error))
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
