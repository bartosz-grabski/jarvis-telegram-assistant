"""The tools for Google Calendar.

Claude knows a calendar by its place in the settings, because its ID is often an email address.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field

from assistant.calendars import NOT_SET_UP, CalendarClosed, Calendars
from assistant.events import Event, days_of, show_when
from assistant.toolkit import Input, Tool, ToolContext, ToolError, ToolOutcome, _json

GONE = "There is no such event in that calendar. It may have been deleted. Use list_events."


def _real_day(value: str) -> str:
    date.fromisoformat(value)  # Raises ValueError for a day such as 30 February.
    return value


Day = Annotated[
    str,
    Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="A local date, as YYYY-MM-DD."),
    AfterValidator(_real_day),
]


class ListEvents(Input):
    first_day: Day
    last_day: Day


class ReadEvent(Input):
    calendar: int = Field(description="The event's calendar number from list_events.")
    id: str = Field(description="The event's id from list_events.")


async def _list_events(args: ListEvents, ctx: ToolContext) -> ToolOutcome:
    first, last = date.fromisoformat(args.first_day), date.fromisoformat(args.last_day)
    calendars, zone = _calendars(ctx), ctx.owner.time_zone
    events, truncated = await calendars.between(first, last)
    listed = [
        _describe(event, calendars.ids, zone)
        | {"days": [str(day) for day in days_of(event, zone) if first <= day <= last]}
        for event in events
    ]
    return ToolOutcome(_json({"events": listed, "truncated": truncated}))


async def _read_event(args: ReadEvent, ctx: ToolContext) -> ToolOutcome:
    calendars = _calendars(ctx)
    calendar_id = _calendar_id(calendars, args.calendar)
    event = await calendars.find(calendar_id, args.id)
    if event is None:
        raise ToolError(GONE)
    series = await calendars.find(calendar_id, event.series_id) if event.series_id else None
    shown = _without_ids(event, calendars.ids)
    why_not = why_read_only(shown)
    details = {
        "description": shown.description,
        "guests": shown.guests,
        "more_guests": shown.more_guests,
        "organiser": shown.organiser,
        "why_not": why_not,
    }
    return ToolOutcome(
        _json(
            _describe(event, calendars.ids, ctx.owner.time_zone)
            | _filled(details)
            | {"can_change": not why_not, "version": version(event, series)}
        )
    )


def version(event: Event, series: Event | None) -> str:
    """Changes when the event or its series does. `series` is None if it doesn't repeat."""
    etags = _json([event.etag, series.etag if series else None])
    return hashlib.sha256(etags.encode()).hexdigest()[:16]


def why_read_only(event: Event) -> str:
    """Empty if Jarvis may change it."""
    # First, because such an event comes without its organiser and so looks like the owner's.
    if event.busy_only:
        return "Google shows only that the calendar is busy then, not the event itself."
    if not event.own:
        return f"It is organised by {event.organiser or 'someone else'}, who can change it."
    if event.kind != "default":
        return "This kind of event can only be changed in Google Calendar."
    return ""


def _calendars(ctx: ToolContext) -> Calendars:
    if ctx.calendars is None or not ctx.calendars.ids:
        raise CalendarClosed(NOT_SET_UP)
    return ctx.calendars


def _calendar_id(calendars: Calendars, number: int) -> str:
    count = len(calendars.ids)
    if not 1 <= number <= count:
        raise ToolError(f"There is no calendar {number}. The numbers go from 1 to {count}.")
    return calendars.ids[number - 1]


def _describe(event: Event, ids: Sequence[str], zone: ZoneInfo) -> dict[str, Any]:
    described = {
        "calendar": ids.index(event.calendar_id) + 1,
        "id": event.id,
        "title": event.title,
        "when": show_when(event, zone),
    }
    return described | _filled(
        {
            "place": event.place,
            "repeats": bool(event.series_id or event.rule),
            "busy_only": event.busy_only,
        }
    )


def _filled(fields: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in fields.items() if value}


def _without_ids(event: Event, ids: Sequence[str]) -> Event:
    """An event in one calendar can have another one as its organiser or guest."""
    names = {id.casefold(): f"calendar {number}" for number, id in enumerate(ids, 1)}

    def name(address: str) -> str:
        return names.get(address.casefold(), address)

    guests = tuple(name(guest) for guest in event.guests)
    return replace(event, organiser=name(event.organiser), guests=guests)


TOOLS: list[Tool] = [
    Tool(
        "list_events",
        "List the events in the user's Google calendars from first_day to last_day, both "
        "included. Times are local, and days are those of the asked ones that the event touches. "
        "busy_only means that Google hides what the event is. If truncated is true, some are "
        "missing: say so, or ask for fewer days.",
        ListEvents,
        "read",
        _list_events,
    ),
    Tool(
        "read_event",
        "Read one event's details, such as its description and guests. organiser is given only if "
        "it is someone else, and why_not says why you can't change the event. more_guests means "
        "that Google left some out.",
        ReadEvent,
        "read",
        _read_event,
    ),
]
