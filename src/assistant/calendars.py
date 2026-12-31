"""Every call to Google Calendar. Only the calendars listed in the settings can be used.

A temporary failure that lasts is raised as it came. Its text can quote a calendar's ID, so only
its type may be logged or shown.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

from assistant.config import Limits
from assistant.drive import call_google
from assistant.events import Event, days_of, from_google, midnight, starts_at

WAITS = (1, 2)  # seconds before the second and the third try
TOO_FAST = (b'"rateLimitExceeded"', b'"userRateLimitExceeded"')
USED_UP = (b'"quotaExceeded"', b'"dailyLimitExceeded"')
SWITCHED_OFF = (b'"accessNotConfigured"', b'"SERVICE_DISABLED"')
GONE = (404, 410)
DEFAULT_LIMITS = Limits()
NOT_SET_UP = 'The calendar isn\'t set up yet. See "Google Calendar" in docs/features.md.'
SERVICE_OFF = "The Google Calendar service isn't switched on in the bot's project."


class CalendarError(Exception):
    """The message is fit to show the user and holds no IDs."""


class CalendarClosed(CalendarError):
    """The calendar isn't listed in the settings, or the bot has no access or too little."""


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
        request = self._service.events().get(calendarId=calendar_id, eventId=event_id)
        item = await self._call_for_event(calendar_id, request)
        if item is None or item.get("status") == "cancelled":
            return None
        return from_google(calendar_id, item)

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

    async def _call_for_event(self, calendar_id: str, request: Any) -> Any:
        """None if the event is gone. Google answers the same when the whole calendar is closed."""
        try:
            return await self._send(request)
        except HttpError as error:
            if error.status_code not in GONE:
                self._raise_if_closed(calendar_id, error)
                raise
        events = self._service.events()
        await self._call(calendar_id, events.list(calendarId=calendar_id, maxResults=1))
        return None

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


def _has_reason(error: HttpError, reasons: Sequence[bytes]) -> bool:
    return any(reason in error.content for reason in reasons)


def _is_busy(error: HttpError) -> bool:
    if error.status_code == 403:
        return _has_reason(error, TOO_FAST)
    return error.status_code == 429 or error.status_code >= 500
