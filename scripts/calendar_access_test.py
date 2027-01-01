"""Check what the bot can do with a Google Calendar that is shared with it.

Use a new, empty calendar, never your own: the script refuses one with events. It deletes what it
makes. Share the calendar with the bot's address as "Make changes and see event details".

Needs `gcloud auth application-default login`, and the Google Calendar service in the bot's project:

    gcloud services enable calendar-json.googleapis.com --project=PROJECT_ID

    uv run python scripts/calendar_access_test.py --calendar YOUR_CALENDAR_ID
    uv run python scripts/calendar_access_test.py --calendar YOUR_CALENDAR_ID --guest

The second form tries an event with a guest. First add one event titled "Jarvis guest test" to the
calendar, with another address of yours as its guest. Google emails that address.
"""

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import sleep
from typing import Any
from uuid import uuid4

import google.auth
from google.auth import impersonated_credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from push_secrets import ScriptError, setting

SCOPE = "https://www.googleapis.com/auth/calendar.events"
TITLE = "Jarvis access test"
GUEST_TITLE = "Jarvis guest test"
HOUR = timedelta(hours=1)
WEEK = timedelta(weeks=1)
NOT_SHARED = (
    "The bot can't open this calendar. Check the ID. Share the calendar with the bot's address, "
    "which this shows: terraform -chdir=infra/bootstrap output assistant_email"
)
SWITCHED_OFF = (
    "The Google Calendar service isn't switched on in the bot's project, or was only just "
    "switched on. Then wait a few minutes."
)
WRONG_PERMISSION = (
    "The bot can open this calendar, but not with the right permission. Share it as "
    '"Make changes and see event details". A change can take a few minutes to work.'
)


@dataclass(frozen=True)
class Finding:
    question: str
    answer: str
    ok: bool = True  # False only if Jarvis can't use the calendar at all


class _Calendar:
    """One calendar, and the events made in it."""

    def __init__(self, service: Any, id: str) -> None:
        self._events = service.events()
        self._id = id
        self._made: list[str] = []

    def all(self) -> list[dict]:
        """Without cancelled events. Raises ScriptError if the bot can't read and change them."""
        found: list[dict] = []
        token = None
        while True:
            request = self._events.list(calendarId=self._id, pageToken=token)
            try:
                page = request.execute()
            except HttpError as error:
                if b"accessNotConfigured" in error.content or b"SERVICE_DISABLED" in error.content:
                    raise ScriptError(SWITCHED_OFF) from None
                if error.status_code in (403, 404):
                    raise ScriptError(NOT_SHARED) from None
                raise
            if page.get("accessRole") not in ("writer", "owner"):
                raise ScriptError(WRONG_PERMISSION)
            found += _live(page.get("items", []))
            token = page.get("nextPageToken")
            if not token:
                return found

    def make(self, start: datetime, rule: str = "", id: str = "") -> dict:
        body = {"id": id or uuid4().hex, "summary": TITLE, **_times(start)}
        if rule:
            body["recurrence"] = [f"RRULE:{rule}"]
        # Noted first: a request that seems to fail may still have made the event.
        self._made.append(body["id"])
        request = self._events.insert(calendarId=self._id, body=body, sendUpdates="none")
        return request.execute()

    def change(self, id: str, body: dict, etag: str = "", tell: str = "none") -> dict:
        request = self._events.patch(calendarId=self._id, eventId=id, body=body, sendUpdates=tell)
        return _send(request, etag)

    def delete(self, id: str, etag: str = "", tell: str = "none") -> None:
        _send(self._events.delete(calendarId=self._id, eventId=id, sendUpdates=tell), etag)

    def get(self, id: str) -> dict:
        return self._events.get(calendarId=self._id, eventId=id).execute()

    def occurrences(self, id: str, original_start: str = "") -> list[dict]:
        """With `original_start`, only the one planned for then."""
        only = {"originalStart": original_start} if original_start else {}
        found = self._events.instances(calendarId=self._id, eventId=id, **only).execute()["items"]
        return sorted(_live(found), key=lambda event: event["originalStartTime"]["dateTime"])

    def clean_up(self) -> None:
        """Delete everything made here, trying again if Google refuses, and say what is left."""
        left = dict.fromkeys(self._made, "")
        for wait in (0, 2, 5):
            if left:
                sleep(wait)
            left = {id: why for id in left if (why := self._failure(id))}
        if left:
            reasons = ", ".join(sorted(set(left.values())))
            print(
                f'Delete by hand: {len(left)} event(s) titled "{TITLE}" ({reasons}).',
                file=sys.stderr,
            )

    def _failure(self, id: str) -> str:
        """Why an event couldn't be deleted, or nothing if it is gone."""
        try:
            self.delete(id)
        except HttpError as error:
            return "" if error.status_code in (404, 410) else f"status {error.status_code}"
        except Exception as error:
            return type(error).__name__
        return ""


def _live(events: list[dict]) -> list[dict]:
    """Google can list cancelled occurrences too, without even a start."""
    return [event for event in events if event.get("status") != "cancelled"]


def _send(request: Any, etag: str) -> Any:
    if etag:
        request.headers["If-Match"] = etag
    return request.execute()


def _times(start: datetime) -> dict:
    return {
        "start": {"dateTime": start.isoformat(), "timeZone": "UTC"},
        "end": {"dateTime": (start + HOUR).isoformat(), "timeZone": "UTC"},
    }


def _start(event: dict) -> datetime:
    return datetime.fromisoformat(event["start"]["dateTime"])


# Without a guest


def check(service: Any, calendar: str) -> list[Finding]:
    """Raises ScriptError, before anything is written, if the calendar can't be used for this."""
    events = _Calendar(service, calendar)
    if events.all():
        raise ScriptError("This calendar is not empty. Use a new one, never your own.")
    day = datetime.now(UTC).replace(hour=9, minute=0, second=0, microsecond=0)
    start = day + timedelta(days=30)
    try:
        basics = _basics(events, start)
        if not basics.ok:
            return [basics]
        return [
            basics,
            _ask("Is a change with an outdated If-Match refused?", _old_change, events, start),
            _ask("Is a deletion with an outdated If-Match refused?", _old_delete, events, start),
            _ask("What does a second event with the same ID do?", _same_id, events, start),
            _ask("What happens to an occurrence when its series moves?", _moved, events, start),
            _ask("And to one that was moved by hand before?", _moved_by_hand, events, start),
            _ask("And to one moved by hand when its series is split?", _split, events, start),
            _ask(
                "Does an occurrence that was never changed on its own keep its etag?",
                _same_etag,
                events,
                start,
            ),
            _ask("Can it be changed with If-Match and that etag?", _change_one, events, start),
            _ask(
                "Is a change of it with an outdated If-Match refused?",
                _old_change_of_one,
                events,
                start,
            ),
            _ask("Is it found by its original start?", _by_start, events, start),
            _ask("Is its ID the series' ID and its original start?", _id_form, events, start),
        ]
    finally:
        events.clean_up()


def _ask(question: str, find: Callable[..., str], events: _Calendar, start: datetime) -> Finding:
    try:
        return Finding(question, find(events, start))
    except HttpError as error:
        return Finding(question, f"couldn't tell (status {error.status_code})")
    except Exception as error:
        return Finding(question, f"couldn't tell ({type(error).__name__})")


def _basics(events: _Calendar, start: datetime) -> Finding:
    question = "Can the bot create, read, change and delete an event?"
    try:
        id = events.make(start)["id"]
        events.change(id, {"location": "Here"})
        if events.get(id).get("location") != "Here":
            return Finding(question, "no, the change wasn't saved", ok=False)
        events.delete(id)
    except HttpError as error:
        return Finding(question, f"no (status {error.status_code})", ok=False)
    return Finding(question, "yes")


def _refused(write: Callable[[], Any]) -> str:
    try:
        write()
    except HttpError as error:
        if error.status_code != 412:
            raise
        return "yes"
    return "no"


def _old_change(events: _Calendar, start: datetime) -> str:
    event = events.make(start)
    events.change(event["id"], {"location": "Here"})
    return _refused(lambda: events.change(event["id"], {"location": "There"}, event["etag"]))


def _old_delete(events: _Calendar, start: datetime) -> str:
    event = events.make(start)
    events.change(event["id"], {"location": "Here"})
    return _refused(lambda: events.delete(event["id"], event["etag"]))


def _same_id(events: _Calendar, start: datetime) -> str:
    event = events.make(start)
    try:
        events.make(start, id=event["id"])
    except HttpError as error:
        return f"refused with status {error.status_code}"
    return "accepted"


def _moved(events: _Calendar, start: datetime) -> str:
    series = events.make(start, "FREQ=WEEKLY;COUNT=4")["id"]
    before = events.occurrences(series)[2]
    events.change(series, _times(start + HOUR))
    same = [e for e in events.occurrences(series) if e["id"] == before["id"]]
    if not same:
        listed = "not listed under its old ID"
    elif same[0]["originalStartTime"] == before["originalStartTime"]:
        listed = "keeps its ID and original start"
    else:
        listed = "keeps its ID, with a new original start"
    return f"{listed}; the old ID gives {_status(events, before['id'])}"


def _moved_by_hand(events: _Calendar, start: datetime) -> str:
    series = events.make(start, "FREQ=WEEKLY;COUNT=4")["id"]
    by_hand = start + 2 * WEEK + 5 * HOUR
    events.change(events.occurrences(series)[2]["id"], _times(by_hand))
    events.change(series, _times(start + HOUR))
    starts = [_start(event) for event in events.occurrences(series)]
    if by_hand in starts:
        return "it keeps its own time"
    if start + 2 * WEEK + HOUR in starts:
        return "it went back to the series' time"
    return "it is gone"


def _split(events: _Calendar, start: datetime) -> str:
    """As for "this and following": the new series first, then the end of the old one."""
    series = events.make(start, "FREQ=WEEKLY;COUNT=4")["id"]
    by_hand = events.occurrences(series)[2]["id"]
    events.change(by_hand, _times(start + 2 * WEEK + 5 * HOUR))
    events.make(start + WEEK + HOUR, "FREQ=WEEKLY;COUNT=3")
    until = f"{start + WEEK - timedelta(seconds=1):%Y%m%dT%H%M%SZ}"
    events.change(series, {"recurrence": [f"RRULE:FREQ=WEEKLY;UNTIL={until}"]})
    if by_hand in [event["id"] for event in events.occurrences(series)]:
        return "it stays in the old series"
    return f"it is gone ({_status(events, by_hand)})"


# An occurrence that was never changed on its own. Jarvis changes one in the same way.


def _untouched(events: _Calendar, start: datetime) -> tuple[str, dict]:
    """The ID of a new series, and its third occurrence."""
    series = events.make(start, "FREQ=WEEKLY;COUNT=4")["id"]
    return series, events.get(events.occurrences(series)[2]["id"])


def _same_etag(events: _Calendar, start: datetime) -> str:
    _, event = _untouched(events, start)
    return "yes" if events.get(event["id"])["etag"] == event["etag"] else "no"


def _change_one(events: _Calendar, start: datetime) -> str:
    _, event = _untouched(events, start)
    try:
        events.change(event["id"], {"location": "Here"}, event["etag"])
    except HttpError as error:
        return f"no, it was refused with status {error.status_code}"
    saved = events.get(event["id"]).get("location") == "Here"
    return "yes" if saved else "no, it wasn't saved"


def _old_change_of_one(events: _Calendar, start: datetime) -> str:
    _, event = _untouched(events, start)
    events.change(event["id"], {"location": "Here"})
    return _refused(lambda: events.change(event["id"], {"location": "There"}, event["etag"]))


def _by_start(events: _Calendar, start: datetime) -> str:
    series, event = _untouched(events, start)
    found = events.occurrences(series, event["originalStartTime"]["dateTime"])
    if [each["id"] for each in found] == [event["id"]]:
        return "yes"
    return f"no, it gives {len(found)} events"


def _id_form(events: _Calendar, start: datetime) -> str:
    """As `Calendars` makes the ID to look one up."""
    series, event = _untouched(events, start)
    planned = datetime.fromisoformat(event["originalStartTime"]["dateTime"]).astimezone(UTC)
    return "yes" if event["id"] == f"{series}_{planned:%Y%m%dT%H%M%SZ}" else "no"


def _status(events: _Calendar, id: str) -> str:
    try:
        return f"status {events.get(id).get('status')}"
    except HttpError as error:
        return f"status {error.status_code}"


# With a guest


def check_guest(service: Any, calendar: str) -> list[Finding]:
    events = _Calendar(service, calendar)
    found = events.all()
    usable = len(found) == 1 and found[0].get("summary", "").startswith(GUEST_TITLE)
    if not usable or not found[0].get("attendees"):
        raise ScriptError(
            f'The calendar must hold one event, titled "{GUEST_TITLE}", with a guest. '
            "Add it in Google Calendar, and remove any other."
        )
    [event] = found
    own = "yes" if event.get("organizer", {}).get("self") else "no"
    return [
        Finding("Does Google say that the calendar's owner organises it?", own),
        Finding(
            "Can the bot change an event with a guest?", _allowed(_change_title, events, event)
        ),
        Finding("Can the bot delete an event with a guest?", _allowed(_delete, events, event)),
    ]


def _allowed(write: Callable[[_Calendar, dict], bool], events: _Calendar, event: dict) -> str:
    try:
        return "yes" if write(events, event) else "no, it wasn't saved"
    except HttpError as error:
        return f"no (status {error.status_code})"


def _change_title(events: _Calendar, event: dict) -> bool:
    title = f"{GUEST_TITLE}, changed"
    events.change(event["id"], {"summary": title}, tell="all")
    return events.get(event["id"])["summary"] == title


def _delete(events: _Calendar, event: dict) -> bool:
    events.delete(event["id"], tell="all")
    return True


# Running it


def show(findings: list[Finding]) -> int:
    for finding in findings:
        print(f"{'ok    ' if finding.ok else 'FAILED'}  {finding.question} {finding.answer}")
    return 0 if all(finding.ok for finding in findings) else 1


def calendar_service(assistant: str) -> Any:
    """Google Calendar, signed in as the bot."""
    owner, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    bot = impersonated_credentials.Credentials(owner, assistant, [SCOPE])
    return build("calendar", "v3", credentials=bot, cache_discovery=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--calendar", required=True, help="ID of an empty calendar made for this")
    parser.add_argument("--guest", action="store_true", help="try the event with a guest")
    args = parser.parse_args()
    try:
        assistant = f"assistant@{setting('project_id')}.iam.gserviceaccount.com"
        service = calendar_service(assistant)
        return show((check_guest if args.guest else check)(service, args.calendar))
    except ScriptError as error:
        print(error, file=sys.stderr)
    except Exception as error:
        # Only the type: the message could quote the calendar's ID.
        print(f"Failed: {type(error).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
