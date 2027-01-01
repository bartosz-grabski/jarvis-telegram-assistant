"""Saving the links between reminders and calendar events when a series is split."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from assistant.calendars import Calendars
from assistant.event_reminders import follow_split
from assistant.events import Event
from assistant.models import EventLink, Notice, Schedule
from assistant.schedules import sent_schedules, with_schedules
from assistant.store import Store

FOLLOW_SECONDS = 30  # for everything here, also waiting for a tick that is at work
TRIES = 5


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

    async def _left(self, series: Event, new_id: str) -> list[Schedule | Notice]:
        """Those about this series that don't know the new one yet."""
        # The messages first: a tap can turn one into schedules in between.
        notices = await self._store.open_notices(self._clock())
        records = [*notices, *await self._store.schedules()]
        return [r for r in records if any(_misses(link, series, new_id) for link in _links_of(r))]

    def _is_held(self, record: Schedule | Notice) -> bool:
        """A tick is sending it. Saved now, that tick couldn't save, and would send it again."""
        until = record.lease_until if isinstance(record, Schedule) else None
        return until is not None and until > self._clock()

    async def _save(
        self,
        calendars: Calendars,
        record: Schedule | Notice,
        first: Event,
        series: Event,
        new_id: str,
    ) -> None:
        """Does nothing if someone else changed, used or cancelled it since it was read.

        Nor if a tick has taken it since.
        """
        links = [link for link in _links_of(record) if _misses(link, series, new_id)]
        others = {id for link in links for id in (link.series_id, *link.split_off)} - {series.id}
        found = [await calendars.find(series.calendar_id, id) for id in sorted(others)]
        now = [series, *(other for other in found if other)]

        def follow(schedule: Schedule) -> Schedule:
            if schedule.event not in links:
                return schedule
            followed = follow_split(schedule.event, first, new_id, self._zone, now)
            return replace(schedule, event=followed)

        if isinstance(record, Notice):
            rows = [row for row in record.rows if row.file_id]
            sent = [follow(schedule) for schedule in sent_schedules(record)]
            await self._store.replace_rows(record, with_schedules(rows, sent))
            return
        await self._store.move_schedule(
            record.id,
            record.next_at,
            record.next_at,
            event=follow(record).event,
            read=record.event,
            free_at=self._clock(),
        )


def _misses(link: EventLink, series: Event, new_id: str) -> bool:
    """Whether it is about this series and doesn't know the new one yet."""
    return (
        link.calendar_id == series.calendar_id
        and series.id in (link.series_id, *link.split_off)
        and new_id not in link.split_off
    )


def _links_of(record: Schedule | Notice) -> list[EventLink]:
    """Empty if it is about something else, or can't be read, so that Snooze can't use it."""
    try:
        sent = sent_schedules(record) if isinstance(record, Notice) else [record]
    except ValidationError:
        return []
    return [schedule.event for schedule in sent if schedule.event]
