"""Saving the links between reminders and calendar events when a series is split."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from assistant.calendars import Calendars
from assistant.event_reminders import follow_split
from assistant.events import Event
from assistant.models import EventLink, Schedule
from assistant.store import Store

FOLLOW_SECONDS = 30  # for everything here
LEASE_SECONDS = 20  # of it, for a tick that is at work
TRIES = 5


class Followers:
    """Makes the reminders of a series carry on with the new one that is split off it.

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

        async with asyncio.timeout(FOLLOW_SECONDS):
            for _ in range(LEASE_SECONDS):
                if not any(self._is_held(s) for s in await self._left(series, new_id)):
                    break
                await self._sleep(1)
            for _ in range(TRIES):
                left = await self._left(series, new_id)
                if not left:
                    return
                for schedule in left:
                    await self._save(calendars, schedule, first, series, new_id)
        raise RuntimeError("The reminders kept changing")

    async def _left(self, series: Event, new_id: str) -> list[Schedule]:
        """Those about this series that don't know the new one yet."""
        return [
            schedule
            for schedule in await self._store.schedules()
            if (link := schedule.event)
            and link.calendar_id == series.calendar_id
            and series.id in (link.series_id, *link.split_off)
            and new_id not in link.split_off
        ]

    def _is_held(self, schedule: Schedule) -> bool:
        """A tick is sending it. Saved now, that tick couldn't save, and would send it again."""
        return schedule.lease_until is not None and schedule.lease_until > self._clock()

    async def _save(
        self, calendars: Calendars, schedule: Schedule, first: Event, series: Event, new_id: str
    ) -> None:
        """Does nothing if someone else changed or cancelled it since it was read."""
        link: EventLink = schedule.event
        others = {link.series_id, *link.split_off} - {series.id}
        found = [await calendars.find(link.calendar_id, id) for id in sorted(others)]
        now = [series, *(each for each in found if each)]
        await self._store.move_schedule(
            schedule.id,
            schedule.next_at,
            schedule.next_at,
            event=follow_split(link, first, new_id, self._zone, now),
            read=link,
        )
