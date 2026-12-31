"""Every call to Google Calendar. Only the calendars listed in the settings can be used.

A temporary failure that lasts is raised as it came. Its text can quote a calendar's ID, so only
its type may be logged or shown.
"""

import asyncio
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

from assistant.config import Limits
from assistant.drive import call_google
from assistant.events import (
    Event,
    days_of,
    from_google,
    has_values,
    midnight,
    show_when,
    starts_at,
    version,
    why_read_only,
    without_ids,
)
from assistant.models import PendingEvent

WAITS = (1, 2)  # seconds before the second and the third try
TOO_FAST = (b'"rateLimitExceeded"', b'"userRateLimitExceeded"')
USED_UP = (b'"quotaExceeded"', b'"dailyLimitExceeded"')
SWITCHED_OFF = (b'"accessNotConfigured"', b'"SERVICE_DISABLED"')
GONE = (404, 410)
TAKEN = 409  # an event with this ID exists, or did before it was deleted
CHANGED = 412  # the event isn't the version that If-Match names
ADDRESS = re.compile(r"\S@\S")
DEFAULT_LIMITS = Limits()
NOT_SET_UP = 'The calendar isn\'t set up yet. See "Google Calendar" in docs/features.md.'
SERVICE_OFF = "The Google Calendar service isn't switched on in the bot's project."

logger = logging.getLogger(__name__)


# saved: Google accepted our write.
# as_wanted: it didn't, but the event is as asked. Our write or someone else may have done that.
# changed_since: nothing was saved, because the event is no longer as it was read.
# unknown: it may have been saved, and that couldn't be checked.
type Saved = Literal["saved", "as_wanted", "changed_since", "unknown"]
# What the event shows after a failed try. None: it is still as it was before.
type Seen = tuple[Saved, Event | None] | None
# Is given whether an earlier write may have been saved, and then changed by someone else.
type Look = Callable[[bool], Awaitable[Seen]]


class CalendarError(Exception):
    """The message is fit to show the user and holds no IDs."""


class CalendarClosed(CalendarError):
    """The calendar isn't listed in the settings, or the bot has no access or too little."""


class TryAgain(CalendarError):
    """A temporary failure. Nothing was sent, so the same request can work later."""


class Calendars:
    def __init__(
        self,
        service: Any,
        ids: Sequence[str],
        address: str,
        seconds: float,
        zone: ZoneInfo,
        limits: Limits = DEFAULT_LIMITS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """`address` is the bot's own, which the calendars are shared with."""
        self._service = service
        self._ids = tuple(ids)
        self._address = address
        self._seconds = seconds
        self._zone = zone
        self._limits = limits
        self._sleep = sleep

    @property
    def ids(self) -> tuple[str, ...]:
        """In the order of the settings. For the code only: Claude and the user get the number."""
        return self._ids

    def require(self, calendar_id: str) -> str:
        if not self._ids:
            raise CalendarClosed(NOT_SET_UP)
        if calendar_id not in self._ids:
            raise CalendarClosed("That calendar isn't listed in the settings.")
        return calendar_id

    async def between(self, first: date, last: date) -> tuple[list[Event], bool]:
        """Events that touch these local days, in order of start, and whether some were cut off.

        Without working locations and events that the owner declined.
        """
        if not self._ids:
            raise CalendarClosed(NOT_SET_UP)
        if last < first:
            raise CalendarError("The last day is before the first.")
        if (last - first).days >= self._limits.calendar_days:
            raise CalendarError(f"At most {self._limits.calendar_days} days can be listed at once.")
        lists = await asyncio.gather(*(self._between(id, first, last) for id in self._ids))
        found = sorted((event for events in lists for event in events), key=self._order)
        limit = self._limits.calendar_events
        return found[:limit], len(found) > limit

    async def find(self, calendar_id: str, event_id: str) -> Event | None:
        """None if the event was deleted or cancelled."""
        self.require(calendar_id)
        item = await self._item(calendar_id, event_id)
        if item is None or item.get("status") == "cancelled":
            return None
        return from_google(calendar_id, item)

    async def find_with_series(
        self, calendar_id: str, event_id: str
    ) -> tuple[Event | None, Event | None]:
        """The event, and its series if it is one occurrence. An event that is gone has neither."""
        event = await self.find(calendar_id, event_id)
        if event is None or not event.series_id:
            return event, None
        return event, await self.find(calendar_id, event.series_id)

    async def name(self, calendar_id: str) -> str:
        """For the user. A number if the name can't be read or would show an address."""
        number = self._ids.index(self.require(calendar_id)) + 1
        name = ""
        try:
            request = self._service.events().list(calendarId=calendar_id, maxResults=1)
            name = (await self._call(calendar_id, request)).get("summary", "").strip()
        except Exception as error:
            logger.warning("A calendar's name was not read: %s", type(error).__name__)
        ids = {id.casefold() for id in self._ids}
        if not name or name.casefold() in ids or ADDRESS.search(name):
            return f"calendar {number}"
        return name

    async def occurrences(
        self, series: Event, since: datetime, cancelled: bool = False
    ) -> tuple[list[Event], bool]:
        """Those that end after `since`, in order of start, and whether some were left out.

        At most `calendar_events` of them, because a series may have no end. Google promises no
        order, so those left out aren't always the last. A deleted series gives an empty list.
        """
        id = self.require(series.calendar_id)
        limit = self._limits.calendar_events
        found: list[Event] = []
        token = None
        while len(found) <= limit:
            request = self._service.events().instances(
                calendarId=id,
                eventId=series.id,
                timeMin=since.isoformat(),
                showDeleted=cancelled,
                pageToken=token,
            )
            page = await self._call_for_event(id, request)
            if page is None:
                return [], False
            events = [from_google(id, item) for item in page.get("items", [])]
            # Google can list cancelled ones that weren't asked for.
            found += [event for event in events if cancelled or not event.cancelled]
            token = page.get("nextPageToken")
            if not token:
                break
        return sorted(found, key=self._order)[:limit], len(found) > limit

    # Writing. These raise an error only if nothing was saved: Google said no, or that there were
    # too many requests. After a server error or no answer, the result is unknown unless the event
    # shows what happened.

    async def create(self, key: str, body: dict) -> tuple[Saved, Event | None]:
        """In the first calendar. A `key` makes a second event only if its first was deleted."""
        if not self._ids:
            raise CalendarClosed(NOT_SET_UP)
        saved, event = await self._insert(hashlib.sha256(key.encode()).hexdigest()[:32], body)
        if saved == "changed_since":  # Google never gives a deleted event's ID to a new one.
            return await self._insert(uuid4().hex, body)
        return saved, event

    async def patch(
        self, event: Event, body: dict, tell: bool = False
    ) -> tuple[Saved, Event | None]:
        """Changes only what is in `body`. `tell` makes Google email the guests."""
        id = self.require(event.calendar_id)

        def request() -> Any:
            return _if_unchanged(
                event,
                self._service.events().patch(
                    calendarId=id, eventId=event.id, body=body, sendUpdates=_who(tell)
                ),
            )

        async def look(in_doubt: bool) -> Seen:
            now = await self.find(id, event.id)
            if now and has_values(now, body):
                return "as_wanted", now
            if now and now.etag == event.etag:
                return None
            return "unknown" if in_doubt else "changed_since", None

        return await self._write(id, request, look)

    async def delete(self, event: Event, tell: bool = False) -> Saved:
        """`tell` makes Google email the guests. `as_wanted` also if the event was already gone."""
        id = self.require(event.calendar_id)

        def request() -> Any:
            return _if_unchanged(
                event,
                self._service.events().delete(
                    calendarId=id, eventId=event.id, sendUpdates=_who(tell)
                ),
            )

        async def look(in_doubt: bool) -> Seen:
            now = await self.find(id, event.id)
            if now is None:
                return "as_wanted", None
            if now.etag == event.etag:
                return None
            return "unknown" if in_doubt else "changed_since", None

        saved, _ = await self._write(id, request, look)
        return saved

    # After a tap. These give the message for the user, which never says more than is known.

    async def carry_out(self, request: PendingEvent) -> str:
        """Do it if the event is still as it was shown. Raises TryAgain if nothing was sent."""
        nothing = f"Nothing was {_verb(request)}."
        if request.scope != "this":
            return f"I can change or delete only one event of a series at a time. {nothing}"
        try:
            event, series = await self.find_with_series(request.calendar_id, request.event_id)
        except CalendarClosed as error:
            return f"{error} {nothing}"
        except Exception as error:
            logger.warning("Button %s: no event was read: %s", request.id, type(error).__name__)
            raise TryAgain(f"I couldn't read the event in Google Calendar. {nothing}") from None
        if event is None:
            if request.action == "delete":
                return f"{request.title} was already gone from the calendar."
            return f"{request.title} is no longer in the calendar. {nothing}"
        if why_not := why_read_only(without_ids(event, self._ids)):
            return f"{why_not} {nothing}"
        if version(event, series) != request.version:
            return _changed_since(request, nothing)
        try:
            saved, now = await self._carry_out(request, event)
        except CalendarClosed as error:
            return f"{error} {nothing}"
        except HttpError as error:
            logger.warning("Button %s was refused: HttpError %d", request.id, error.status_code)
            if _is_busy(error) or _has_reason(error, USED_UP):
                why = "Google Calendar is getting too many requests."
                raise TryAgain(f"{why} {nothing}") from None
            return f"Google Calendar refused it. {nothing}"
        if saved == "changed_since":
            return _changed_since(request, nothing)
        if saved == "unknown":
            return unconfirmed(request)
        if saved == "as_wanted":
            return _as_wanted(request)
        shown = now or event
        # Not that they were emailed, because Google doesn't say.
        told = " I asked Google to email the guests." if request.tell else ""
        return f"{_verb(request).capitalize()} {shown.title}, {show_when(shown, self._zone)}.{told}"

    async def _carry_out(self, request: PendingEvent, event: Event) -> tuple[Saved, Event | None]:
        """`event` was just read, so its etag is the one that Google compares."""
        if request.action == "delete":
            return await self.delete(event, request.tell), None
        return await self.patch(event, request.body, request.tell)

    async def outcome(self, request: PendingEvent) -> str:
        """What the event shows about a tap that was cut off."""
        try:
            event, series = await self.find_with_series(request.calendar_id, request.event_id)
            if event and version(event, series) == request.version:
                return f"{request.title} was not {_verb(request)}."
            if request.action == "delete":
                done = event is None
            else:
                done = event is not None and has_values(event, request.body)
        except Exception as error:
            logger.warning("Button %s was not checked: %s", request.id, type(error).__name__)
            done = False
        if not done:
            return unconfirmed(request)
        return _as_wanted(request)

    async def _insert(self, event_id: str, body: dict) -> tuple[Saved, Event | None]:
        """`changed_since` means that the ID belongs to a deleted event."""
        id = self._ids[0]

        def request() -> Any:
            return self._service.events().insert(
                calendarId=id, body=body | {"id": event_id}, sendUpdates=_who(False)
            )

        async def look(_: bool) -> Seen:
            item = await self._item(id, event_id)
            if item is None:
                return None
            if item.get("status") == "cancelled":
                return "changed_since", None
            return "saved", from_google(id, item)

        return await self._write(id, request, look)

    async def _write(
        self,
        calendar_id: str,
        request: Callable[[], Any],
        look: Look,
    ) -> tuple[Saved, Event | None]:
        """A try that fails may still have been saved, so `look` comes before the next one.

        Without an answer, or after a server error, a try can even be carried out later. The next
        one is safe all the same, because Google refuses an outdated version and a used ID. But if
        none of them is confirmed, the result stays unknown.
        """
        in_doubt = False
        for wait in (*WAITS, None):
            try:
                item = await call_google(request(), self._seconds)
                return "saved", from_google(calendar_id, item) if item else None
            except Exception as error:
                failure = error
            status = failure.status_code if isinstance(failure, HttpError) else None
            refused = status is not None and status < 500 and status != TAKEN
            in_doubt = in_doubt or not refused
            # httplib2 can send a request twice by itself, and show only the refusal of the second.
            if in_doubt or status in (CHANGED, *GONE):
                try:
                    seen = await look(in_doubt)
                except Exception as error:
                    if isinstance(error, CalendarClosed) and status in GONE and not in_doubt:
                        raise  # That is why Google didn't find the event.
                    return "unknown", None
                if seen:
                    return seen
                if not in_doubt:
                    return "changed_since", None
            if wait is None or (refused and not _is_busy(failure)):
                break
            await self._sleep(wait)
        if in_doubt:
            return "unknown", None
        self._raise_if_closed(calendar_id, failure)
        raise failure

    async def _between(self, id: str, first: date, last: date) -> list[Event]:
        """Stops once there are more than can be shown."""
        found: list[Event] = []
        token = None
        while len(found) <= self._limits.calendar_events:
            request = self._service.events().list(
                calendarId=id,
                singleEvents=True,
                orderBy="startTime",
                timeMin=midnight(first, self._zone).isoformat(),
                timeMax=midnight(last + timedelta(days=1), self._zone).isoformat(),
                pageToken=token,
            )
            page = await self._call(id, request)
            events = [from_google(id, item) for item in page.get("items", [])]
            found += [event for event in events if self._is_listed(event, first, last)]
            token = page.get("nextPageToken")
            if not token:
                break
        return found

    def _is_listed(self, event: Event, first: date, last: date) -> bool:
        if event.declined or event.kind == "workingLocation":
            return False
        # In a calendar with another time zone, Google also gives the all-day events next to these.
        days = days_of(event, self._zone)
        return days[0] <= last and days[-1] >= first

    def _order(self, event: Event) -> datetime:
        # In UTC, because Python ignores clock changes between times of the same zone.
        return starts_at(event, self._zone).astimezone(UTC)

    async def _item(self, calendar_id: str, event_id: str) -> dict | None:
        """As Google gives it, also if it is cancelled."""
        request = self._service.events().get(calendarId=calendar_id, eventId=event_id)
        return await self._call_for_event(calendar_id, request)

    async def _call_for_event(self, calendar_id: str, request: Any) -> Any:
        """None if the event is gone. Google answers the same when the whole calendar is closed."""
        try:
            return await self._send(request)
        except HttpError as error:
            if error.status_code not in GONE:
                self._raise_if_closed(calendar_id, error)
                raise
        await self._check_open(calendar_id)
        return None

    async def _check_open(self, calendar_id: str) -> None:
        events = self._service.events()
        await self._call(calendar_id, events.list(calendarId=calendar_id, maxResults=1))

    async def _call(self, calendar_id: str, request: Any) -> Any:
        try:
            return await self._send(request)
        except HttpError as error:
            self._raise_if_closed(calendar_id, error)
            raise

    async def _send(self, request: Any) -> Any:
        """Tries again if Google is busy."""
        for wait in WAITS:
            try:
                return await call_google(request, self._seconds)
            except HttpError as error:
                if not _is_busy(error):
                    raise
            await self._sleep(wait)
        return await call_google(request, self._seconds)

    def _raise_if_closed(self, calendar_id: str, error: HttpError) -> None:
        """Without Google's error, which quotes the ID."""
        if error.status_code not in (403, *GONE) or _has_reason(error, TOO_FAST + USED_UP):
            return
        if _has_reason(error, SWITCHED_OFF):
            raise CalendarClosed(SERVICE_OFF) from None
        number = self._ids.index(calendar_id) + 1
        raise CalendarClosed(
            f"I can't open calendar {number} in the settings. Share it with {self._address} as "
            '"Make changes and see event details".'
        ) from None


def unconfirmed(request: PendingEvent) -> str:
    told = " The guests may have been emailed." if request.tell else ""
    what = f"{request.title} was {_verb(request)}"
    return f"I couldn't confirm whether {what}.{told} Please check the calendar."


def _as_wanted(request: PendingEvent) -> str:
    """Without saying who did it, because that isn't known."""
    told = " I couldn't confirm whether the guests were emailed." if request.tell else ""
    if request.action == "delete":
        return f"{request.title} is gone from the calendar.{told}"
    return f"The change to {request.title} is in the calendar.{told}"


def _verb(request: PendingEvent) -> str:
    return "deleted" if request.action == "delete" else "changed"


def _changed_since(request: PendingEvent, nothing: str) -> str:
    return (
        f"{request.title} has changed since I asked you. {nothing} "
        "If you still want it, ask me again."
    )


def _who(tell: bool) -> str:
    return "all" if tell else "none"


def _if_unchanged(event: Event, request: Any) -> Any:
    """Google then refuses the request if the event was changed since it was read."""
    request.headers["If-Match"] = event.etag
    return request


def _has_reason(error: HttpError, reasons: Sequence[bytes]) -> bool:
    return any(reason in error.content for reason in reasons)


def _is_busy(error: HttpError) -> bool:
    if error.status_code == 403:
        return _has_reason(error, TOO_FAST)
    return error.status_code == 429 or error.status_code >= 500
