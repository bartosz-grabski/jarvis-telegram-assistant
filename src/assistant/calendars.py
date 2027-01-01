"""Every call to Google Calendar. Only the calendars listed in the settings can be used.

A temporary failure that lasts is raised as it came. Its text can quote a calendar's ID, so only
its type may be logged or shown.
"""

import asyncio
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

from assistant import drive
from assistant.config import Limits
from assistant.drive import call_google
from assistant.event_reminders import expected_at, first_to_wait_for, remind_at
from assistant.events import (
    Event,
    count_of,
    days_of,
    end_before,
    from_google,
    has_end,
    has_values,
    midnight,
    original_start,
    same_rule,
    show_when,
    starts_at,
    version,
    why_read_only,
    without_ids,
)
from assistant.models import EventLink, PendingEvent
from assistant.series import (
    BY_PLAN,
    GUESTS_SPLIT,
    REMINDERS_FOLLOW,
    Risks,
    Scope,
    changed_alone,
    is_planned,
    split_result,
)

WAITS = (1, 2)  # seconds before the second and the third try
TOO_FAST = (b'"rateLimitExceeded"', b'"userRateLimitExceeded"')
USED_UP = (b'"quotaExceeded"', b'"dailyLimitExceeded"')
SWITCHED_OFF = (b'"accessNotConfigured"', b'"SERVICE_DISABLED"')
GONE = (404, 410)
TAKEN = 409  # an event with this ID exists, or did before it was deleted
CHANGED = 412  # the event isn't the version that If-Match names
ADDRESS = re.compile(r"\S@\S")
DEFAULT_LIMITS = Limits()
# For reminders: the most events of one list, and how far back and ahead it goes, in days.
LOOK_LIMIT = 1000
LOOK_BACK = 366
LOOK_AHEAD = 8  # doubled until an event is found
LOOK_UP_SINGLY = 3  # the most occurrences that are looked up one by one if a list can tell too
LOOK_UPS_AT_ONCE = 10
LOOK_FAR_AHEAD = 3700  # 29 February can be 8 years away
NOT_SET_UP = 'The calendar isn\'t set up yet. See "Google Calendar" in docs/features.md.'
SERVICE_OFF = "The Google Calendar service isn't switched on in the bot's project."

logger = logging.getLogger(__name__)


# saved: Google accepted our write.
# as_wanted: it didn't, but the event is as asked. Our write or someone else may have done that.
# changed_since: nothing was saved, because the event is no longer as it was read.
# unknown: it may have been saved, and that couldn't be checked.
type Saved = Literal["saved", "as_wanted", "changed_since", "unknown"]
# Of a split. both: the new series was made, but the old one wasn't ended. maybe_both: it was made,
# and whether the old one ended isn't known. unknown: the old one is unchanged, and it isn't known
# whether the new one was made. old_gone: it was made, and someone else deleted the whole old one.
type SavedPart = Saved | Literal["both", "maybe_both", "old_gone"]
# What the event shows after a failed try. None: it is still as it was before.
type Seen = tuple[Saved, Event | None] | None
# Is given whether an earlier write may have been saved, and then changed by someone else.
type Look = Callable[[bool], Awaitable[Seen]]
# Makes the reminders of a series carry on with a new one. Is given the first event of the new one
# as it is in the old series, that series before the split, and the new one's ID.
type Follow = Callable[[Calendars, Event, Event, str], Awaitable[None]]


class CalendarError(Exception):
    """The message is fit to show the user and holds no IDs."""


class CalendarClosed(CalendarError):
    """The calendar isn't listed in the settings, or the bot has no access or too little."""


class TryAgain(CalendarError):
    """A temporary failure. Nothing was sent, so the same request can work later."""


@dataclass(frozen=True)
class Linked:
    """What a reminder is about, as `after_look` needs it. The series are those that are there."""

    events: list[Event]
    series: list[Event]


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
        *,
        follow: Follow | None = None,
    ) -> None:
        """`address` is the bot's own, which the calendars are shared with.

        `follow` runs before a new series is made to split one. If it fails, nothing is split.
        """
        self._service = service
        self._ids = tuple(ids)
        self._address = address
        self._seconds = seconds
        self._zone = zone
        self._limits = limits
        self._sleep = sleep
        self._follow = follow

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
        self,
        series: Event,
        since: datetime | None,
        cancelled: bool = False,
        before: datetime | None = None,
        planned: datetime | date | None = None,
        limit: int = 0,
    ) -> tuple[list[Event], bool]:
        """Those that end after `since` and start before `before`, in order of start.

        With `planned`, only the one with that original start. Also says whether some were left out.

        At most `limit` or `calendar_events` of them, because a series may have no end. Google
        promises no order, so those left out aren't always the last. A deleted series gives an
        empty list.
        """
        id = self.require(series.calendar_id)
        limit = limit or self._limits.calendar_events
        limits = {"timeMin": since, "timeMax": before, "originalStart": planned}
        found: list[Event] = []
        token = None
        while len(found) <= limit:
            request = self._service.events().instances(
                calendarId=id,
                eventId=series.id,
                showDeleted=cancelled,
                pageToken=token,
                **{name: at.isoformat() for name, at in limits.items() if at},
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

    async def look(self, link: EventLink, now: datetime) -> Linked:
        """Everything that `after_look` must know about the events of a reminder.

        An event that isn't in it is gone, so this raises if anything couldn't be read.
        """
        id = self.require(link.calendar_id)
        if not link.series_id:
            event = await self.find(id, link.event_id)
            return Linked([event] if event else [], [])
        ids = dict.fromkeys([link.series_id, *link.split_off])
        found = await asyncio.gather(*(self.find(id, each) for each in ids))
        series = {each.id: each for each in found if each}
        events: list[Event] = []
        if link.every:
            for part in series.values():
                events += await self._coming(link, part, now)
        missing: dict[str, list[datetime | date]] = {}
        for series_id, planned in expected_at(link, list(series.values()), self._zone):
            if not any(e.series_id == series_id and _was_planned(e, planned) for e in events):
                missing.setdefault(series_id, []).append(planned)
        for series_id, planned in missing.items():
            events += await self._all_planned_for(series[series_id], planned)
        return Linked(events, list(series.values()))

    async def _all_planned_for(
        self, series: Event, planned: Sequence[datetime | date]
    ) -> list[Event]:
        """Those with these original starts, wherever they are now. The others are gone.

        With a long lead there can be 60 of them, and a look has only seconds.
        """
        if len(planned) > LOOK_UP_SINGLY and series.rule and has_end(series.rule):
            whole, cut_off = await self.occurrences(series, None, limit=LOOK_LIMIT)
            if not cut_off:
                return [e for e in whole if any(_was_planned(e, each) for each in planned)]
        free = asyncio.Semaphore(LOOK_UPS_AT_ONCE)

        async def look_up(each: datetime | date) -> list[Event]:
            async with free:
                return await self._planned_for(series, each)

        try:
            async with asyncio.TaskGroup() as group:
                found = [group.create_task(look_up(each)) for each in planned]
        except ExceptionGroup as errors:
            raise errors.exceptions[0] from None  # which tells if the calendar is closed
        return [event for task in found for event in task.result()]

    async def _coming(self, link: EventLink, series: Event, now: datetime) -> list[Event]:
        """Those since the last look, up to at least the first whose reminder is still to come."""
        if not series.rule:
            return [_alone(series)]
        since = max(link.looked_at or now, now - timedelta(days=LOOK_BACK))
        ahead = max(first_to_wait_for(link, now), self._order(series), link.starts_at or now)

        async def until(before: datetime | None) -> list[Event]:
            events, cut_off = await self.occurrences(series, since, before=before, limit=LOOK_LIMIT)
            if cut_off:
                raise CalendarError("I couldn't read all events of this series.")
            return events

        days = LOOK_AHEAD
        while True:
            events = await until(ahead + timedelta(days=days))
            if days > LOOK_FAR_AHEAD or any(remind_at(link, e, self._zone) > now for e in events):
                return events
            if has_end(series.rule):
                return await until(None)
            days *= 2

    async def _planned_for(self, series: Event, planned: datetime | date) -> list[Event]:
        """The one with this original start, wherever it is now. Empty only if it is gone.

        Google doesn't promise how it makes the IDs, so one that isn't found by that is looked for
        by its original start. Both must fail before it counts as gone.
        """
        if not series.rule:
            return [each for each in [_alone(series)] if _was_planned(each, planned)]
        stamp = f"{planned:%Y%m%d}"
        if isinstance(planned, datetime):
            stamp = f"{planned.astimezone(UTC):%Y%m%dT%H%M%SZ}"
        event = await self.find(series.calendar_id, f"{series.id}_{stamp}")
        if event and _was_planned(event, planned):
            return [event]
        listed, cut_off = await self.occurrences(series, None, planned=planned)
        found = [each for each in listed if _was_planned(each, planned)]
        if cut_off and not found:
            raise CalendarError("I couldn't read all events of this series.")
        return found

    async def at_risk(self, series: Event, since: datetime | None) -> tuple[list[Event], bool]:
        """Occurrences cancelled or changed one by one, and whether there may be more.

        With `since`, only those that were planned for then or later.
        """
        _, found, cut_off = await self._changed_alone(series, since)
        return found, cut_off

    async def _changed_alone(
        self, series: Event, since: datetime | None
    ) -> tuple[list[Event], list[Event], bool]:
        """Those planned for before `since`, the others, and whether there may be more."""
        planned, cut_off = await self._planned(series, since)
        before: list[Event] = []
        later: list[Event] = []
        for event in planned:
            if changed_alone(event, series, self._zone):
                (before if since and self._moment(event) < since else later).append(event)
        return before, later, cut_off

    async def dates_before(self, event: Event, series: Event) -> int | None:
        """How many dates of a series that ends after a number come before `event`.

        Cancelled ones too, because Google counts them. 0 if the series has no such number, and
        None if they can't be counted.
        """
        count = count_of(series.rule)
        if count is None:
            return 0
        since = self._moment(event)
        planned, cut_off = await self._planned(series, since)
        if cut_off or len(planned) != count:
            return None
        return sum(self._moment(other) < since for other in planned)

    async def _planned(self, series: Event, since: datetime | None) -> tuple[list[Event], bool]:
        """Every occurrence, also cancelled ones, and whether some may be missing.

        Two lists, so that a long past doesn't use up the limit for what comes after `since`. One
        moved by hand can be in the other list, so which part it belongs to is told by its original
        start.
        """
        if since is None:
            found, cut_off = await self.occurrences(series, None, cancelled=True)
        else:
            # A day earlier, because an all-day event is on another moment in another zone.
            later, late_cut = await self.occurrences(series, since - timedelta(days=1), True)
            earlier, early_cut = await self.occurrences(series, None, True, before=since)
            found = list({event.id: event for event in earlier + later}.values())
            cut_off = late_cut or early_cut
        return [event for event in found if is_planned(event, series)], cut_off

    def _moment(self, event: Event) -> datetime:
        start = original_start(event)
        return start if isinstance(start, datetime) else midnight(start, self._zone)

    async def risks(self, event: Event, series: Event, scope: Scope, body: dict) -> Risks:
        """Of a change or deletion of more than one event. An empty `body` deletes."""
        splits = scope == "following"
        split = self._moment(event) if splits else None
        before, changed, cut_off = await self._changed_alone(series, split)
        gone_too: list[Event] = []
        left: list[Event] = []
        if split:
            gone_too = [e for e in changed if not e.cancelled and self._order(e) < split]
            left = [e for e in before if not e.cancelled and self._order(e) >= split]
        with_guests = [event, series, *changed]
        guests = dict.fromkeys(guest for each in with_guests for guest in each.guests)
        # A new text alone leaves them as they are, and so does a deletion.
        loses = bool(body) and (splits or bool(body.keys() & {"start", "end"}))
        return Risks(
            changed=tuple(changed) if loses else (),
            gone_too=tuple(gone_too),
            left=tuple(left),
            cut_off=cut_off,
            extras=bool(body) and splits and any(e.has_extras for e in with_guests),
            guests=tuple(guests),
            more_guests=any(each.more_guests for each in with_guests),
        )

    # Writing. These raise an error only if nothing was saved: Google said no, or that there were
    # too many requests. After a server error or no answer, the result is unknown unless the event
    # shows what happened.

    async def create(
        self,
        key: str,
        body: dict,
        calendar_id: str = "",
        before: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[Saved, Event | None]:
        """In the first calendar, unless another is given.

        A `key` makes a second event only if its first was deleted. `before` is given each ID before
        it is used.
        """
        if not self._ids:
            raise CalendarClosed(NOT_SET_UP)
        id = self.require(calendar_id or self._ids[0])
        for event_id in (_id_for(key), uuid4().hex):
            if before:
                await before(event_id)
            saved, event = await self._insert(id, event_id, body)
            if saved != "changed_since":  # Google never gives a deleted event's ID to a new one.
                break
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

    async def save_scope(
        self, event: Event, series: Event, scope: Scope, body: dict, tell: bool, key: str
    ) -> tuple[SavedPart, Event | None]:
        """Change this and the following events, or all. `body` is from `change_body`.

        `key` is for the new series of a split, so that trying again can't make a second one. The
        event is None unless the whole change is known to be there.
        """
        if scope == "all":
            return await self.patch(series, body, tell)

        async def follow(new_id: str) -> None:
            await self._carry_reminders_over(event, series, new_id)

        saved, new = await self.create(key, body, series.calendar_id, follow)
        if new is None:
            return "unknown", None  # The old series must stay, or events could be lost.
        # From here on something is saved, so nothing may be raised.
        try:
            ended = await self.delete_scope(event, series, "following", False)
        except Exception as error:
            logger.warning("An old series was not ended: %s", type(error).__name__)
            return "both", None
        if ended == "changed_since":
            try:
                gone = await self.find(series.calendar_id, series.id) is None
            except Exception as error:
                logger.warning("An old series was not checked: %s", type(error).__name__)
                return "maybe_both", None
            return ("old_gone" if gone else "both"), None
        return ("maybe_both", None) if ended == "unknown" else (saved, new)

    async def _carry_reminders_over(self, first: Event, series: Event, new_id: str) -> None:
        """Before the new series exists, so that no reminder can miss it."""
        if self._follow is None:
            return
        try:
            await self._follow(self, first, series, new_id)
        except Exception as error:
            logger.warning("Reminders were not carried over: %s", type(error).__name__)
            raise TryAgain(
                "I couldn't make the reminders carry on with the new series. Nothing was changed."
            ) from None

    async def delete_scope(self, event: Event, series: Event, scope: Scope, tell: bool) -> Saved:
        """Delete all events, or end the series before `event`."""
        if scope == "all":
            return await self.delete(series, tell)
        rule = list(end_before(series.rule, original_start(event)))
        saved, _ = await self.patch(series, {"recurrence": rule}, tell)
        return saved

    # After a tap. These give the message for the user, which never says more than is known.

    async def carry_out(self, request: PendingEvent) -> str:
        """Do it if the event is still as it was shown. Raises TryAgain if nothing was sent."""
        nothing = f"Nothing was {_verb(request)}."
        checked = await self._check(request, nothing)
        if isinstance(checked, str):
            return checked
        event, series = checked
        try:
            saved, now = await self._carry_out(request, event, series)
        except CalendarClosed as error:
            return f"{error} {nothing}"
        except HttpError as error:
            logger.warning("Button %s was refused: HttpError %d", request.id, error.status_code)
            if _is_busy(error) or _has_reason(error, USED_UP):
                why = "Google Calendar is getting too many requests."
                raise TryAgain(f"{why} {nothing}") from None
            return f"Google Calendar refused it. {nothing}"
        if saved != "saved":
            return _not_simply_saved(request, saved, nothing)
        # Not that they were emailed, because Google doesn't say.
        told = " I asked Google to email the guests." if request.tell else ""
        done = _verb(request).capitalize()
        if request.scope == "this":
            shown = now or event
            return f"{done} {shown.title}, {show_when(shown, self._zone)}.{told}"
        stay = " The events before stay as they were." if request.scope == "following" else ""
        follow = f" {REMINDERS_FOLLOW}" if _is_split(request) else ""
        return f"{done} {_part(request)}.{_by_plan(request) or stay}{follow}{told}"

    async def _check(self, request: PendingEvent, nothing: str) -> tuple[Event, Event] | str:
        """The event and its series, or itself, just read. A text if it can't be done any more."""
        risks = Risks()
        try:
            event, series = await self.find_with_series(request.calendar_id, request.event_id)
            # An occurrence that was cancelled doesn't mean that its series is gone.
            left = event or await self._series_of(request)
            series = series or event
            if event and request.scope != "this" and _version(event, series) == request.version:
                risks = await self.risks(event, series, request.scope, request.body)
        except CalendarClosed as error:
            return f"{error} {nothing}"
        except Exception as error:
            logger.warning("Button %s: no event was read: %s", request.id, type(error).__name__)
            raise TryAgain(f"I couldn't read the event in Google Calendar. {nothing}") from None
        if left is None:
            if request.action == "delete":
                return f"{_what(request)} was already gone from the calendar."
            return f"{_what(request)} is no longer in the calendar. {nothing}"
        if event is None:
            return _changed_since(request, nothing)
        if why_not := self.why_read_only(event, series):
            return f"{why_not} {nothing}"
        if _version(event, series) != request.version:
            return _changed_since(request, nothing)
        if request.scope == "following" and request.action == "change" and risks.tell:
            return f"{GUESTS_SPLIT} {nothing}"
        if request.scope != "this" and risks.mark != request.risks:
            return _changed_since(request, nothing)
        return event, series

    def why_read_only(self, event: Event, series: Event) -> str:
        """Empty if Jarvis may change both. Fit to show the user."""
        shown = (without_ids(each, self._ids) for each in (event, series))
        return next(filter(None, map(why_read_only, shown)), "")

    async def _series_of(self, request: PendingEvent) -> Event | None:
        if not request.series_id:
            return None
        return await self.find(request.calendar_id, request.series_id)

    async def _carry_out(
        self, request: PendingEvent, event: Event, series: Event
    ) -> tuple[SavedPart, Event | None]:
        """Both were just read, so their etags are the ones that Google compares."""
        if request.scope != "this":
            if request.action == "delete":
                return await self.delete_scope(event, series, request.scope, request.tell), None
            return await self.save_scope(
                event, series, request.scope, request.body, request.tell, request.id
            )
        if request.action == "delete":
            return await self.delete(event, request.tell), None
        return await self.patch(event, request.body, request.tell)

    async def outcome(self, request: PendingEvent) -> str:
        """What the calendar shows about a tap that was cut off."""
        try:
            found = await self._look_after(request)
        except Exception as error:
            logger.warning("Button %s was not checked: %s", request.id, type(error).__name__)
            found = "unknown"
        if found == "unchanged":
            return f"{_what(request)} was not {_verb(request)}."
        if found in ("both", "old_gone"):
            return split_result(request.title, _day(request), found)
        return _as_wanted(request) if found == "done" else unconfirmed(request)

    async def _look_after(
        self, request: PendingEvent
    ) -> Literal["unchanged", "done", "both", "old_gone", "unknown"]:
        event, series = await self.find_with_series(request.calendar_id, request.event_id)
        unchanged = event is not None and version(event, series) == request.version
        if _is_split(request):
            new = await self.find(request.calendar_id, _id_for(request.id))
            if new is None:
                return "unchanged" if unchanged else "unknown"
            old = await self._series_of(request)
            if old is None:
                return "old_gone"
            return "done" if _has_ended(old, request.split) else "both"
        if unchanged:
            return "unchanged"
        if request.scope != "this":
            event = await self._series_of(request)
        if request.action == "delete":
            ended = event and request.scope == "following" and _has_ended(event, request.split)
            done = event is None or ended
        else:
            done = event is not None and has_values(event, request.body)
        return "done" if done else "unknown"

    async def _insert(self, id: str, event_id: str, body: dict) -> tuple[Saved, Event | None]:
        """`changed_since` means that the ID belongs to a deleted event. `id` is the calendar."""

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
    both = ""
    if _is_split(request):
        both = f" The old and the new series may both be there from {_day(request)} on."
    what = f"{_part(request)} was {_verb(request)}"
    return f"I couldn't confirm whether {what}.{both}{told} Please check the calendar."


def _as_wanted(request: PendingEvent) -> str:
    """Without saying who did it, because that isn't known."""
    told = " I couldn't confirm whether the guests were emailed." if request.tell else ""
    told = _by_plan(request) + told
    if request.action == "delete":
        return f"{_what(request)} is gone from the calendar.{told}"
    return f"The change to {_part(request)} is in the calendar.{told}"


def _not_simply_saved(request: PendingEvent, saved: SavedPart, nothing: str) -> str:
    if saved == "changed_since":
        return _changed_since(request, nothing)
    if saved == "as_wanted":
        return _as_wanted(request)
    if _is_split(request):
        return split_result(request.title, _day(request), saved)
    return unconfirmed(request)


def _part(request: PendingEvent) -> str:
    """How much of a series it is about, for the middle of a sentence."""
    if request.scope == "all":
        return f"the series {request.title}"
    if request.scope == "following":
        return f"{request.title} from {_day(request)} on"
    return request.title


def _what(request: PendingEvent) -> str:
    """The same for the start of a sentence."""
    part = _part(request)
    return f"The{part.removeprefix('the')}" if request.scope == "all" else part


def _by_plan(request: PendingEvent) -> str:
    return f" {BY_PLAN}" if request.by_plan else ""


def _day(request: PendingEvent) -> str:
    return request.split[:10]


def _is_split(request: PendingEvent) -> bool:
    return request.scope == "following" and request.action == "change"


def _has_ended(series: Event, split: str) -> bool:
    start = datetime.fromisoformat(split) if "T" in split else date.fromisoformat(split)
    return same_rule(series.rule, end_before(series.rule, start))


def _id_for(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def _version(event: Event, series: Event) -> str:
    """`series` is the event itself if it isn't an occurrence."""
    return version(event, None if series is event else series)


def _verb(request: PendingEvent) -> str:
    return "deleted" if request.action == "delete" else "changed"


def _changed_since(request: PendingEvent, nothing: str) -> str:
    return (
        f"{_what(request)} has changed since I asked you. {nothing} "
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


def may_answer_later(error: Exception) -> bool:
    """Whether Google Calendar may answer later. Too many requests are a 403 here."""
    if isinstance(error, HttpError) and _has_reason(error, TOO_FAST + USED_UP):
        return True
    return drive.is_temporary(error)


def _was_planned(event: Event, planned: datetime | date) -> bool:
    start = original_start(event)
    return isinstance(start, datetime) == isinstance(planned, datetime) and start == planned


def _alone(series: Event) -> Event:
    """A series that no longer repeats, as its only occurrence."""
    return replace(series, series_id=series.id, original_start=series.start.isoformat())


def _is_busy(error: HttpError) -> bool:
    if error.status_code == 403:
        return _has_reason(error, TOO_FAST)
    return error.status_code == 429 or error.status_code >= 500
