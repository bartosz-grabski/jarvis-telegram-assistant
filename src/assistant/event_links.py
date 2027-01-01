"""Saving the links between reminders and calendar events when a series is split."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from assistant.calendars import Calendars
from assistant.event_reminders import follow_split
from assistant.events import Event
from assistant.models import EventLink, Notice, Schedule
from assistant.schedules import sent_schedule, with_schedule
from assistant.store import Store

FOLLOW_SECONDS = 30  # for everything here, also waiting for a tick that is at work
TRIES = 5


@dataclass(frozen=True)
class _Linked:
    link: EventLink
    record: Schedule | Notice


class Followers:
    """Makes the reminders of a series carry on with the new one that is split off it.

    Also those in the messages whose buttons still work, because Snooze reads the event again.

    Runs before the split. As long as the new series doesn't exist, the reminders work as before.
    """

    def __init__(
        self,
        store: Store,
        zone: ZoneInfo,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._zone = zone
        self._clock = clock
        self._sleep = sleep

    async def __call__(
        self, calendars: Calendars, first: Event, series: Event, new_id: str
    ) -> None:
        """Raises if one of them couldn't be saved. The arguments are described at `Follow`."""

        waited = tries = 0
        async with asyncio.timeout(FOLLOW_SECONDS):
            while left := await self._left(series, new_id):
                if any(self._is_held(each) for each in left):
                    if waited == FOLLOW_SECONDS:
                        raise TimeoutError
                    waited += 1
                    await self._sleep(1)
                    continue
                if tries == TRIES:
                    raise RuntimeError("The reminders kept changing")
                tries += 1
                for each in left:
                    await self._save(calendars, each, first, series, new_id)

    async def _left(self, series: Event, new_id: str) -> list[_Linked]:
        """Those about this series that don't know the new one yet."""
        # The messages first: a tap can turn one into a schedule in between.
        notices = await self._store.open_notices(self._clock())
        found = [_Linked(link, notice) for notice in notices if (link := _link_of(notice))]
        schedules = await self._store.schedules()
        found += [_Linked(link, schedule) for schedule in schedules if (link := schedule.event)]
        return [
            each
            for each in found
            if each.link.calendar_id == series.calendar_id
            and series.id in (each.link.series_id, *each.link.split_off)
            and new_id not in each.link.split_off
        ]

    def _is_held(self, each: _Linked) -> bool:
        """A tick is sending it. Saved now, that tick couldn't save, and would send it again."""
        until = each.record.lease_until if isinstance(each.record, Schedule) else None
        return until is not None and until > self._clock()

    async def _save(
        self, calendars: Calendars, each: _Linked, first: Event, series: Event, new_id: str
    ) -> None:
        """Does nothing if someone else changed, used or cancelled it since it was read.

        Nor if a tick has taken it since.
        """
        link, record = each.link, each.record
        others = {link.series_id, *link.split_off} - {series.id}
        found = [await calendars.find(link.calendar_id, id) for id in sorted(others)]
        now = [series, *(other for other in found if other)]
        followed = follow_split(link, first, new_id, self._zone, now)
        if isinstance(record, Notice):
            sent = replace(sent_schedule(record), event=followed)
            await self._store.replace_rows(record, with_schedule(record.rows[:-1], sent))
            return
        await self._store.move_schedule(
            record.id,
            record.next_at,
            record.next_at,
            event=followed,
            read=link,
            free_at=self._clock(),
        )


def _link_of(notice: Notice) -> EventLink | None:
    """None if it is about something else, or can't be read, so that Snooze can't use it."""
    try:
        return sent_schedule(notice).event
    except IndexError, ValidationError:
        return None
