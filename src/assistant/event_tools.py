"""The tools for Google Calendar.

Claude knows a calendar by its place in the settings, because its ID is often an email address.
"""

import asyncio
import logging
from collections.abc import Awaitable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import MAXYEAR, MINYEAR, date, datetime
from typing import Annotated, Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field, StringConstraints

from assistant.calendars import NOT_SET_UP, CalendarClosed, CalendarError, Calendars, Saved
from assistant.events import (
    Event,
    EventRepeat,
    days_of,
    new_times,
    show_when,
    to_google_times,
    to_rule,
    version,
    why_read_only,
    with_end,
    without_ids,
)
from assistant.models import PendingEvent
from assistant.telegram import Button
from assistant.toolkit import (
    FOR_APPROVAL,
    WEEKDAYS,
    Input,
    Tool,
    ToolContext,
    ToolError,
    ToolOutcome,
    Weekday,
    _json,
    _record,
)

GONE = "There is no such event in that calendar. It may have been deleted. Use list_events."
READ_AGAIN = (
    "The event changed since you read it. Nothing was saved. Read it again with read_event, and "
    "only retry if their request still clearly applies."
)
WHICH = (
    "This event repeats, and they must say how much of it to change or delete. Nothing was "
    "saved. Unless they already said it, use ask_choice with: only this event, this and following "
    "events, all events. Then give scope."
)
NOT_YET = (
    "You can't change or delete more than one event of a series yet, only this one. Nothing was "
    "saved. Suggest Google Calendar for the rest."
)
WHOLE_SERIES = (
    "This id is the whole series, not one event of it. Nothing was saved. Find the event's own id "
    "with list_events."
)
ONLY_THIS_ONE = "Only this one. The other events of the series stay as they are."
LABELS = {"summary": "Title", "location": "Place", "description": "Description"}
RECORD_SECONDS = 5  # A slow store must not hold up a run that is being stopped.

logger = logging.getLogger(__name__)


def _real_day(value: str) -> str:
    """Also for a day with a time. Raises ValueError for a day such as 30 February."""
    if datetime.fromisoformat(value).year in (MINYEAR, MAXYEAR):
        raise ValueError("this year is out of range")  # The day next to it may not exist.
    return value


Day = Annotated[
    str,
    Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="A local date, as YYYY-MM-DD."),
    AfterValidator(_real_day),
]

EventTime = Annotated[
    str,
    Field(
        pattern=r"^\d{4}-\d{2}-\d{2}(T([01]\d|2[0-3]):[0-5]\d)?$",
        description="Local time as YYYY-MM-DDTHH:MM, or only YYYY-MM-DD for an event that lasts "
        "all day. The end of an all-day event is its last day.",
    ),
    AfterValidator(_real_day),
]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Place = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=8000)]


class ListEvents(Input):
    first_day: Day
    last_day: Day


class ReadEvent(Input):
    calendar: int = Field(description="The event's calendar number from list_events.")
    id: str = Field(description="The event's id from list_events.")


class EventRepeatInput(Input):
    every: Literal["day", "week", "month", "year"]
    weekdays: list[Weekday] | None = Field(
        None,
        min_length=1,
        description="Only for week. The start must be on one of them. If left out, the start's.",
    )
    until: Day | None = Field(None, description="The last day it can be on. Not with count.")
    count: int | None = Field(None, ge=1, description="How many times in all. Not with until.")

    def to_repeat(self) -> EventRepeat:
        return EventRepeat(
            self.every,
            tuple(WEEKDAYS.index(day) for day in self.weekdays or []),
            date.fromisoformat(self.until) if self.until else None,
            self.count,
        )


class CreateEvent(Input):
    title: Title
    start: EventTime
    end: EventTime | None = Field(None, description="If left out: an hour, or one day if all day.")
    place: Place = ""
    description: Description = ""
    repeat: EventRepeatInput | None = None


class DeleteEvent(ReadEvent):
    version: str = Field(description="The version from read_event.")
    scope: Literal["this", "following", "all"] | None = Field(
        None, description="Only for a repeating event, and required there."
    )


class ChangeEvent(DeleteEvent):
    title: Title | None = None
    start: EventTime | None = Field(None, description="Alone, it keeps the event's length.")
    end: EventTime | None = None
    place: Place | None = Field(None, description="Empty clears it.")
    description: Description | None = Field(None, description="Empty clears it.")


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
    event, series = await _find(calendars, args)
    shown = without_ids(event, calendars.ids)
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


async def _find(calendars: Calendars, args: ReadEvent) -> tuple[Event, Event | None]:
    """The event, and its series if it is one occurrence."""
    calendar_id = _calendar_id(calendars, args.calendar)
    event, series = await calendars.find_with_series(calendar_id, args.id)
    if event is None:
        raise ToolError(GONE)
    return event, series


async def _find_to_write(calendars: Calendars, args: DeleteEvent) -> Event:
    """Only if it may be changed, is still as Claude read it, and `scope` fits it."""
    event, series = await _find(calendars, args)
    if why_not := why_read_only(without_ids(event, calendars.ids)):
        raise ToolError(f"{why_not} Nothing was saved.")
    if version(event, series) != args.version:
        raise ToolError(READ_AGAIN)
    _check_scope(event, args.scope)
    return event


async def _create_event(args: CreateEvent, ctx: ToolContext) -> ToolOutcome:
    calendars, zone = _calendars(ctx), ctx.owner.time_zone
    try:
        start, end = with_end(_parse(args.start, zone), _parse(args.end, zone))
        rule = to_rule(args.repeat.to_repeat(), start) if args.repeat else ""
    except ValueError as error:
        raise ToolError(str(error)) from None
    times = to_google_times(start, end, zone.key)
    body = {"summary": args.title} | {name: _filled(time) for name, time in times.items()}
    body |= _filled({"location": args.place, "description": args.description})
    if rule:
        body["recurrence"] = [f"RRULE:{rule}"]
    # The same call made twice in a run then makes one event.
    key = _json([ctx.run_id, args.model_dump()])
    return await _save(ctx, "Created", args.title, calendars.create(key, body))


async def _change_event(args: ChangeEvent, ctx: ToolContext) -> ToolOutcome:
    calendars, zone = _calendars(ctx), ctx.owner.time_zone
    fields = {"summary": args.title, "location": args.place, "description": args.description}
    body: dict[str, Any] = {name: text for name, text in fields.items() if text is not None}
    if not (body or args.start or args.end):
        raise ToolError("Nothing to change was given.")
    event = await _find_to_write(calendars, args)
    after = event
    if args.start or args.end:
        try:
            times = new_times(event, _parse(args.start, zone), _parse(args.end, zone))
        except ValueError as error:
            raise ToolError(str(error)) from None
        changed = to_google_times(*times, event.zone or zone.key)
        body |= changed if args.start else {"end": changed["end"]}
        after = replace(event, start=times[0], end=times[1])
    if event.has_guests:
        shown = {"summary": event.title, "location": event.place, "description": event.description}
        lines = [f"{event.title}, {show_when(event, zone)}"]
        lines += [f'{LABELS[n]}: "{shown[n]}" -> "{body[n]}"' for n in LABELS if n in body]
        if after is not event:
            lines.append(f"Time: {show_when(event, zone)} -> {show_when(after, zone)}")
        name = await calendars.name(event.calendar_id)
        text = "\n".join([f"Change this event in {name}?", *lines])
        await _ask(ctx, args, event, "change", text, body)
        return ToolOutcome(
            "Not saved yet. The user now has the old and new values, and who will be emailed, with "
            "Confirm and Cancel buttons."
        )
    return await _save(ctx, "Changed", event.title, calendars.patch(event, body))


async def _delete_event(args: DeleteEvent, ctx: ToolContext) -> ToolOutcome:
    calendars = _calendars(ctx)
    event = await _find_to_write(calendars, args)
    name = await calendars.name(event.calendar_id)
    when = show_when(event, ctx.owner.time_zone)
    text = f"Delete this event from {name}?\n{event.title}, {when}"
    await _ask(ctx, args, event, "delete", text, {})
    return ToolOutcome("Not deleted yet. The user now has the event with Delete and Keep buttons.")


async def _ask(
    ctx: ToolContext,
    args: DeleteEvent,
    event: Event,
    action: Literal["change", "delete"],
    text: str,
    body: dict[str, Any],
) -> None:
    """Send the question. The app does the rest after a tap, without Claude."""
    request = PendingEvent(
        id=uuid4().hex,
        action=action,
        scope=args.scope or "this",
        calendar_id=event.calendar_id,
        event_id=event.id,
        version=args.version,
        title=event.title,
        body=body,
        tell=event.has_guests,
        expires_at=ctx.buttons_expire(),
    )
    await ctx.store.save_event_request(request)
    lines = [text]
    if event.series_id:
        lines.append(ONLY_THIS_ONE)
    if event.has_guests:
        lines.append(_who_is_emailed(without_ids(event, _calendars(ctx).ids)))
    yes, no = request.labels
    buttons = [Button(yes, f"{yes.lower()}:{request.id}"), Button(no, f"keep:{request.id}")]
    await ctx.telegram.send("\n".join(lines), [buttons])
    what = "deleting" if action == "delete" else "a change to"
    await _record(ctx, f"{FOR_APPROVAL}{what} the event {event.title}.")


def _who_is_emailed(event: Event) -> str:
    guests = [guest for guest in event.guests if guest]
    if not guests:
        return "Google will email the guests, but doesn't show who they are."
    more = ", and more" if event.more_guests or len(guests) < len(event.guests) else ""
    return f"Google will email the guests: {', '.join(guests)}{more}"


def _check_scope(event: Event, scope: str | None) -> None:
    """Refuse unless the change is to this one event."""
    if not (event.series_id or event.rule):
        if scope in ("following", "all"):
            raise ToolError("This event doesn't repeat, so leave out scope. Nothing was saved.")
    elif scope is None:
        raise ToolError(WHICH)
    elif scope != "this":
        raise ToolError(NOT_YET)
    elif event.rule:
        raise ToolError(WHOLE_SERIES)


def _parse(value: str | None, zone: ZoneInfo) -> datetime | date | None:
    if value is None:
        return None
    if "T" in value:
        return datetime.fromisoformat(value).replace(tzinfo=zone)
    return date.fromisoformat(value)


async def _save(
    ctx: ToolContext,
    verb: Literal["Created", "Changed"],
    title: str,
    writing: Awaitable[tuple[Saved, Event | None]],
) -> ToolOutcome:
    """Wait for the write, and record what is known about it even if the run is stopped."""
    what = f"The {'new event' if verb == 'Created' else 'change to the event'} {title}"
    try:
        saved, event = await writing
        if event is not None:
            when = show_when(event, ctx.owner.time_zone)
            kind, first = ("repeating event", "first ") if event.rule else ("event", "")
            await _record(ctx, f"{verb} the {kind} {event.title}, {first}{when}.")
        elif saved == "unknown":
            await _record(ctx, f"{what}: I couldn't confirm whether it was saved. Please check.")
    except asyncio.CancelledError:
        with suppress(TimeoutError):
            async with asyncio.timeout(RECORD_SECONDS):
                await _record(ctx, f"{what} may have been saved. Please check the calendar.")
        raise
    except CalendarError:
        raise
    except Exception as error:
        # Only the type: the message can quote the calendar's ID.
        logger.warning("Run %s: an event was not saved: %s", ctx.run_id, type(error).__name__)
        raise ToolError(
            "Google Calendar refused it. Nothing was saved. Tell them to try again later."
        ) from None
    if event is not None:
        described = _describe(event, _calendars(ctx).ids, ctx.owner.time_zone)
        return ToolOutcome(f"Saved. {_json(described)}")
    if saved == "changed_since":
        raise ToolError(READ_AGAIN)
    raise ToolError(
        "I couldn't confirm whether this was saved. Don't repeat it. Look with list_events, and "
        "tell them if it is still unclear."
    )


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
    Tool(
        "create_event",
        "Create an event in the user's first calendar. It is saved at once, so ask first if the "
        "day or time is unclear. Only a result that starts with Saved means that it was saved. "
        "For a repeating event, the id given back is the whole series. Repeating every month or "
        "year skips those without the start's day, such as the 31st. You can't add guests.",
        CreateEvent,
        "write",
        _create_event,
    ),
    Tool(
        "change_event",
        "Change one event's title, time, place or description. Read it with read_event first. "
        "Fields left out stay as they are. It is saved at once, so ask first if the event, day or "
        "time is unclear. If the event has guests, the user gets Confirm and Cancel buttons "
        "instead, because Google emails the guests. Only a result that starts with Saved means "
        "that it was saved. You can't change guests, how often an event repeats, or which "
        "calendar it is in, and undo doesn't cover events.",
        ChangeEvent,
        "write",
        _change_event,
    ),
    Tool(
        "delete_event",
        "Propose to delete an event. Read it with read_event first. The user gets Delete and Keep "
        "buttons, with who will be emailed if it has guests, and it is deleted only if they tap "
        "Delete. So don't ask first, unless it is unclear which event they mean.",
        DeleteEvent,
        "write",
        _delete_event,
    ),
]
