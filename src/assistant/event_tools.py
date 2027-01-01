"""The tools for Google Calendar.

Claude knows a calendar by its place in the settings, because its ID is often an email address.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import MAXYEAR, MINYEAR, date, datetime, time
from typing import Annotated, Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from assistant.calendars import NOT_SET_UP, CalendarClosed, CalendarError, Calendars, SavedPart
from assistant.event_reminders import (
    Step,
    after_look,
    is_after_start,
    is_unsent,
    remind_at,
    skip_passed,
)
from assistant.events import (
    Event,
    EventRepeat,
    days_of,
    new_times,
    quoted,
    show_when,
    to_google_times,
    to_rule,
    version,
    why_read_only,
    with_end,
    without_ids,
)
from assistant.models import EventLink, PendingEvent, Schedule
from assistant.series import (
    CANNOT_COUNT,
    CANNOT_SPLIT,
    GUESTS_SPLIT,
    NO_UNDO,
    NOT_COPIED,
    REMINDERS_FOLLOW,
    Risks,
    Scope,
    can_end,
    change_body,
    part_of,
    show_part,
    split_at,
    split_result,
    times_after,
    warnings,
)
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
WHOLE_SERIES = (
    "This id is the whole series, which only fits the scope all. Nothing was saved. For one event, "
    "or for it and the following ones, find that event's own id with list_events."
)
ONLY_THIS_ONE = "Only this one. The other events of the series stay as they are."
CHANGED_ALL = "Tell them in a few words that past events changed too, and that there is no undo."
DONT_REPEAT = "Don't repeat this call. Tell them exactly this."
WHOLE = {
    "this": "this event",
    "following": "this and the following events",
    "all": "all events of this series",
}
WHEN = (
    "They must say when to remind them. Nothing was saved. Unless they already said it, ask. Then "
    "give minutes_before, or days_before and at."
)
ONE_OR_EVERY = (
    "This event repeats, and they must say whether to remind them of one event or of every one. "
    "Nothing was saved. Unless they already said it, use ask_choice with: only this event, every "
    "event. Then give every_occurrence."
)
NEEDS_AN_EVENT = (
    "This id is the whole series. Nothing was saved. To remind them of one event, find that "
    "event's own id with list_events."
)
CHANGE_TRIES = 3
MOST_MINUTES = 4 * 7 * 24 * 60
MOST_DAYS = 60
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
        None,
        description="Only for a repeating event, and required there. following is this event and "
        "those after it.",
    )


def _with_most(most: int) -> Callable[[dict[str, Any]], None]:
    """Adds the maximum to the number in the schema of an optional field."""

    def add(schema: dict[str, Any]) -> None:
        for each in schema["anyOf"]:
            if each["type"] == "integer":
                each["maximum"] = most

    return add


class ReminderTimes(Input):
    """When to remind of an event."""

    # The most is checked below, to say it in plain words.
    minutes_before: int | None = Field(
        None,
        ge=0,
        description="Before the event starts. Not for an all-day event.",
        json_schema_extra=_with_most(MOST_MINUTES),
    )
    days_before: int | None = Field(
        None,
        ge=0,
        description="Together with at. 0 is the day of the event.",
        json_schema_extra=_with_most(MOST_DAYS),
    )
    at: str | None = Field(
        None,
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="Local time, HH:MM, for days_before.",
    )

    @model_validator(mode="after")
    def _one_way(self) -> ReminderTimes:
        if self.minutes_before is not None and self.minutes_before > MOST_MINUTES:
            raise ValueError(
                f"it can be at most 4 weeks before in minutes, which is {MOST_MINUTES}. Nothing "
                f"was saved. days_before and at go up to {MOST_DAYS} days before"
            )
        if self.days_before is not None and self.days_before > MOST_DAYS:
            raise ValueError(f"it can be at most {MOST_DAYS} days before. Nothing was saved")
        if (self.days_before is None) != (self.at is None):
            raise ValueError("give days_before and at together")
        if self.minutes_before is not None and self.at is not None:
            raise ValueError("give minutes_before, or days_before and at, but not both")
        return self

    @property
    def for_event(self) -> dict[str, Any]:
        """As in an EventLink. Empty if none was given."""
        if self.minutes_before is None and self.at is None:
            return {}
        return {
            "minutes_before": self.minutes_before,
            "days_before": self.days_before,
            "at": time.fromisoformat(self.at) if self.at else None,
        }


class CreateEventReminder(ReadEvent, ReminderTimes):
    every_occurrence: bool | None = Field(
        None,
        description="Only for a repeating event, and required there. false is only this event.",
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


async def _find_to_write(calendars: Calendars, args: DeleteEvent) -> tuple[Event, Event]:
    """Only if it may be changed, is still as Claude read it, and `scope` fits it.

    The second is its series, or the event itself if it isn't an occurrence.
    """
    event, series = await _find(calendars, args)
    if why_not := calendars.why_read_only(event, series or event):
        raise ToolError(f"{why_not} Nothing was saved.")
    if version(event, series) != args.version:
        raise ToolError(READ_AGAIN)
    _check_scope(event, args.scope)
    if event.series_id and series is None:
        raise ToolError(GONE)
    return event, series or event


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
    return await _save(ctx, "Created", args.title, lambda: calendars.create(key, body))


async def _change_event(args: ChangeEvent, ctx: ToolContext) -> ToolOutcome:
    calendars, zone = _calendars(ctx), ctx.owner.time_zone
    fields = {"summary": args.title, "location": args.place, "description": args.description}
    body: dict[str, Any] = {name: text for name, text in fields.items() if text is not None}
    if not (body or args.start or args.end):
        raise ToolError("Nothing to change was given.")
    event, series = await _find_to_write(calendars, args)
    start, end = _parse(args.start, zone), _parse(args.end, zone)
    scope = part_of(event, series, args.scope or "this")
    if scope != "this":
        return await _change_series(ctx, args, scope, event, series, body, start, end)
    after = event
    if start or end:
        try:
            times = new_times(event, start, end)
        except ValueError as error:
            raise ToolError(str(error)) from None
        changed = to_google_times(*times, event.zone or zone.key)
        body |= changed if start else {"end": changed["end"]}
        after = replace(event, start=times[0], end=times[1])
    if event.has_guests:
        lines = [
            f"{event.title}, {show_when(event, zone)}",
            *_changes(event, event, after, body, zone),
        ]
        risks = Risks(guests=event.guests, more_guests=event.more_guests)
        await _ask(ctx, args, "change", scope, event, series, lines, body, risks)
        return ToolOutcome(
            "Not saved yet. The user now has the old and new values, and who will be emailed, with "
            "Confirm and Cancel buttons."
        )
    return await _save(ctx, "Changed", event.title, lambda: calendars.patch(event, body))


async def _change_series(
    ctx: ToolContext,
    args: ChangeEvent,
    scope: Scope,
    event: Event,
    series: Event,
    texts: dict[str, str],
    start: datetime | date | None,
    end: datetime | date | None,
) -> ToolOutcome:
    """This and the following events, or all."""
    calendars, zone, splits = _calendars(ctx), ctx.owner.time_zone, scope == "following"
    if splits and series.has_guests:
        raise ToolError(f"{GUESTS_SPLIT} Nothing was saved.")
    used = await calendars.dates_before(event, series) if splits else 0
    if used is None:
        raise ToolError(f"{CANNOT_COUNT} Nothing was saved.")
    try:
        body = change_body(event, series, scope, texts, start, end, zone, used)
    except ValueError as error:
        raise ToolError(f"{error} Nothing was saved.") from None
    risks = await calendars.risks(event, series, scope, body)
    if splits and risks.tell:
        raise ToolError(f"{GUESTS_SPLIT} Nothing was saved.")
    if risks.need_a_tap:
        before, after = times_after(event, series, scope, body, zone)
        shown = {name: body.get(name, "") for name in texts}
        lines = [show_part(series, event, scope, zone)]
        lines += _changes(series, before, after, shown, zone)
        lines += warnings(risks, event, zone, only_texts=body == texts)
        lines.append(NOT_COPIED if splits else NO_UNDO)
        await _ask(ctx, args, "change", scope, event, series, lines, body, risks)
        return ToolOutcome(
            "Not saved yet. The user now has the old and new values, and what can be lost, who "
            "will be emailed or what couldn't be checked, with Confirm and Cancel buttons."
        )
    # Without the version, so that the same call after a failure can't make a second new series.
    key = _json([ctx.run_id, args.model_dump(exclude={"version"})])
    day = split_at(event, zone)[:10] if splits else ""
    note = f"{REMINDERS_FOLLOW} Tell them: {NOT_COPIED}" if splits else CHANGED_ALL

    def write() -> Awaitable[tuple[SavedPart, Event | None]]:
        return calendars.save_scope(event, series, scope, body, False, key)

    return await _save(ctx, "Changed", series.title, write, note, day)


def _changes(
    old: Event, before: Event, after: Event, body: dict[str, Any], zone: ZoneInfo
) -> list[str]:
    """The old and new values. `before` and `after` hold the times."""
    shown = {"summary": old.title, "location": old.place, "description": old.description}
    lines = [f'{LABELS[n]}: "{shown[n]}" -> "{body[n]}"' for n in LABELS if n in body]
    if (before.start, before.end) != (after.start, after.end):
        lines.append(f"Time: {show_when(before, zone)} -> {show_when(after, zone)}")
    return lines


async def _delete_event(args: DeleteEvent, ctx: ToolContext) -> ToolOutcome:
    calendars, zone = _calendars(ctx), ctx.owner.time_zone
    event, series = await _find_to_write(calendars, args)
    scope = part_of(event, series, args.scope or "this")
    if scope == "this":
        lines = [f"{event.title}, {show_when(event, zone)}"]
        risks = Risks(guests=event.guests, more_guests=event.more_guests)
    else:
        if scope == "following" and not can_end(series.rule):
            raise ToolError(f"{CANNOT_SPLIT} Nothing was saved.")
        lines = [show_part(series, event, scope, zone)]
        lines += [NO_UNDO] if scope == "all" else []
        risks = await calendars.risks(event, series, scope, {})
        lines += warnings(risks, event, zone)
    await _ask(ctx, args, "delete", scope, event, series, lines, {}, risks)
    return ToolOutcome("Not deleted yet. The user now has the event with Delete and Keep buttons.")


async def _ask(
    ctx: ToolContext,
    args: DeleteEvent,
    action: Literal["change", "delete"],
    scope: Scope,
    event: Event,
    series: Event,
    lines: list[str],
    body: dict[str, Any],
    risks: Risks,
) -> None:
    """Send the question. The app does the rest after a tap, without Claude."""
    calendars = _calendars(ctx)
    several = scope != "this"
    request = PendingEvent(
        id=uuid4().hex,
        action=action,
        scope=scope,
        calendar_id=event.calendar_id,
        event_id=event.id,
        version=args.version,
        title=(series if several else event).title,
        body=body,
        tell=risks.tell,
        expires_at=ctx.buttons_expire(),
        series_id=series.id if several else "",
        split=split_at(event, ctx.owner.time_zone) if scope == "following" else "",
        risks=risks.mark if several else "",
        by_plan=scope == "following" and risks.by_plan,
    )
    await ctx.store.save_event_request(request)
    name = await calendars.name(event.calendar_id)
    asked = f"Delete {WHOLE[scope]} from" if action == "delete" else f"Change {WHOLE[scope]} in"
    lines = [f"{asked} {name}?", *lines]
    if event.series_id and not several:
        lines.append(ONLY_THIS_ONE)
    if risks.tell:
        emailed = replace(event, guests=risks.guests, more_guests=risks.more_guests)
        lines.append(_who_is_emailed(without_ids(emailed, calendars.ids)))
    yes, no = request.labels
    buttons = [Button(yes, f"{yes.lower()}:{request.id}"), Button(no, f"keep:{request.id}")]
    await ctx.telegram.send("\n".join(lines), [buttons])
    what = "deleting" if action == "delete" else "a change to"
    await _record(ctx, f"{FOR_APPROVAL}{what} the event {request.title}.")


def _who_is_emailed(event: Event) -> str:
    guests = [guest for guest in event.guests if guest]
    if not guests:
        return "Google will email the guests, but doesn't show who they are."
    more = ", and more" if event.more_guests or len(guests) < len(event.guests) else ""
    return f"Google will email the guests: {', '.join(guests)}{more}"


def _check_scope(event: Event, scope: str | None) -> None:
    """Refuse if it isn't clear how much of a series is meant, or from which event on."""
    if not (event.series_id or event.rule):
        if scope in ("following", "all"):
            raise ToolError("This event doesn't repeat, so leave out scope. Nothing was saved.")
    elif scope is None:
        raise ToolError(WHICH)
    elif event.rule and scope != "all":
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
    write: Callable[[], Awaitable[tuple[SavedPart, Event | None]]],
    note: str = "",
    split: str = "",
) -> ToolOutcome:
    """Write, and record what is known about it even if the run is stopped or the process dies.

    `note` is for Claude if it was saved. `split` is the day from which a series is split.
    """
    what = f"The {'new event' if verb == 'Created' else 'change to the event'} {title}"
    both = f" The old and new series may both be there from {split}." if split else ""
    unsure = f"{what} may have been saved.{both} Please check the calendar."
    # Before the write, because after it the process may not live to say so.
    await _set_unsure(ctx, unsure)
    try:
        saved, event = await write()
        if event is not None:
            when = show_when(event, ctx.owner.time_zone)
            kind, first = ("repeating event", "first ") if event.rule else ("event", "")
            await _record(ctx, f"{verb} the {kind} {event.title}, {first}{when}.")
        elif split and saved != "changed_since":
            await _record(ctx, split_result(title, split, saved))
        elif saved == "unknown":
            await _record(ctx, f"{what}: I couldn't confirm whether it was saved. Please check.")
    except asyncio.CancelledError:
        with suppress(TimeoutError):
            async with asyncio.timeout(RECORD_SECONDS):
                await _record(ctx, unsure)
        raise
    except CalendarError:
        await _set_unsure(ctx, "")
        raise
    except Exception as error:
        await _set_unsure(ctx, "")
        # Only the type: the message can quote the calendar's ID.
        logger.warning("Run %s: an event was not saved: %s", ctx.run_id, type(error).__name__)
        raise ToolError(
            "Google Calendar refused it. Nothing was saved. Tell them to try again later."
        ) from None
    if event is not None:
        described = _describe(event, _calendars(ctx).ids, ctx.owner.time_zone)
        return ToolOutcome(f"Saved. {_json(described)}" + (f"\n{note}" if note else ""))
    if saved == "changed_since":
        await _set_unsure(ctx, "")
        raise ToolError(READ_AGAIN)
    if split:
        raise ToolError(f"{split_result(quoted(title), split, saved)} {DONT_REPEAT}")
    raise ToolError(
        "I couldn't confirm whether this was saved. Don't repeat it. Look with list_events, and "
        "tell them if it is still unclear."
    )


async def _set_unsure(ctx: ToolContext, text: str) -> None:
    """A store that fails or is slow doesn't hold up the write."""
    try:
        async with asyncio.timeout(RECORD_SECONDS):
            await ctx.store.set_unsure(ctx.run_id, text)
    except Exception as error:
        logger.warning("Doubt of %s was not saved: %s", ctx.run_id, type(error).__name__)


# Reminders


async def _create_event_reminder(args: CreateEventReminder, ctx: ToolContext) -> ToolOutcome:
    calendars, times = _calendars(ctx), args.for_event
    if not times:
        raise ToolError(WHEN)
    event, series = await _reading(_find(calendars, args), ctx)
    every = bool(args.every_occurrence)
    if event.series_id or event.rule:
        if args.every_occurrence is None:
            raise ToolError(ONE_OR_EVERY)
        if event.rule and not every:
            raise ToolError(NEEDS_AN_EVENT)
        series = event if event.rule else series
        if series is None:
            raise ToolError(GONE)
    elif every:
        raise ToolError(
            "This event doesn't repeat, so leave out every_occurrence. Nothing was saved."
        )
    link = EventLink(event.calendar_id, "" if every else event.id, every=every)
    if series:
        link = replace(
            link,
            original_start="" if every else event.original_start,
            series_id=series.id,
            series_start=series.start.isoformat(),
            series_zone=series.zone,
        )
    step = await _start(link, times, ctx)
    schedule = Schedule(uuid4().hex, event.title, "event_reminder", step.next_look, event=step.link)
    await ctx.store.save_schedule(schedule)
    return await saved_reminder(schedule, "Saved", ctx)


async def change_event_reminder(
    schedule: Schedule, times: dict[str, Any], ctx: ToolContext
) -> Schedule:
    """With other times, which count from now on, also if it was sent already."""
    if schedule.event.snooze_of:
        raise ToolError(
            "This one was snoozed, so its time can't be changed. Nothing was saved. You can "
            "cancel it, or change the reminder it came from."
        )
    for _ in range(CHANGE_TRIES):
        step = await _start(schedule.event, times, ctx)
        if await ctx.store.move_schedule(
            schedule.id,
            schedule.next_at,
            step.next_look,
            event=step.link,
            read=schedule.event,
        ):
            return replace(schedule, next_at=step.next_look, event=step.link)
        # The app looked at the event in the meantime, or the reminder is gone.
        found = [s for s in await ctx.store.schedules() if s.id == schedule.id]
        if not found:
            break
        schedule = found[0]
    raise ToolError("This reminder just changed. Nothing was saved. Look with list_schedules.")


async def _start(link: EventLink, times: dict[str, Any], ctx: ToolContext) -> Step:
    """The first look with these times. Its link is never None."""
    calendars, zone, now = _calendars(ctx), ctx.owner.time_zone, ctx.clock()
    link = replace(link, **times)
    linked = await _reading(calendars.look(link, now), ctx)
    if not linked.events:
        raise ToolError(f"{GONE} Nothing was saved.")
    about = linked.series if link.every else linked.events
    if link.minutes_before is not None and any(event.all_day for event in about):
        raise ToolError(
            "An all-day event has no start time, so give days_before and at instead of "
            "minutes_before. Nothing was saved. Ask them for the time if they didn't say it."
        )
    if link.minutes_before is None and any(is_after_start(link, event, zone) for event in about):
        raise ToolError(
            f"{link.at:%H:%M} that day is after the event starts, so the reminder would come too "
            "late. Nothing was saved. Tell them, and ask for another time."
        )
    link = replace(link, announced={}, paused=False)
    if link.every:
        link = skip_passed(link, linked.events, now, zone, linked.series)
    elif (when := remind_at(link, linked.events[0], zone)) <= now:
        raise ToolError(
            f"The time for this reminder, {_local(when, zone)}, has already passed. It is now "
            f"{_local(now, zone)}. Nothing was saved. Tell them, and offer another time."
        )
    step = after_look(link, linked.events, now, zone, linked.series)
    if step.link is None or not is_unsent(step.link):
        raise ToolError(
            "The time for this reminder has already passed for all events that are left. Nothing "
            "was saved. Tell them, and offer another time."
        )
    return step


async def _reading[T](call: Awaitable[T], ctx: ToolContext) -> T:
    """So that a failure isn't taken for one while saving."""
    try:
        return await call
    except ToolError, CalendarError:
        raise
    except Exception as error:
        # Only the type: the message can quote the calendar's ID.
        logger.warning("Run %s: no event was read: %s", ctx.run_id, type(error).__name__)
        raise ToolError(
            "I couldn't read the event in Google Calendar. Nothing was saved. Tell them to try "
            "again later."
        ) from None


async def saved_reminder(schedule: Schedule, verb: str, ctx: ToolContext) -> ToolOutcome:
    described = describe_reminder(schedule, ctx.owner.time_zone)
    # One that was made before its event was ever looked at has no time yet.
    when = f", next at {described['remind_at']}" if "remind_at" in described else ""
    await _record(ctx, f"{verb} the event reminder {schedule.title}{when}.")
    return ToolOutcome(f"Saved. {_json(described)}")


def describe_reminder(schedule: Schedule, zone: ZoneInfo) -> dict[str, Any]:
    """Without IDs of the calendar, and without the next look, which isn't when it is sent."""
    link = schedule.event
    described = {"id": schedule.id, "title": schedule.title, "kind": schedule.kind}
    described["event"] = link.title
    if link.starts_at:
        starts = link.starts_at.astimezone(zone)
        described["starts"] = f"{starts:%Y-%m-%d}" if link.all_day else _local(starts, zone)
    # A snoozed one that waits for its original has its old start in `announced`.
    remind = schedule.next_at if link.snooze_of and not link.announced else link.remind_at
    if remind:
        described["remind_at"] = _local(remind, zone)
    if link.minutes_before is not None:
        described["minutes_before"] = link.minutes_before
    elif link.at:
        described |= {"days_before": link.days_before, "at": f"{link.at:%H:%M}"}
    return described | _filled(
        {
            "every_occurrence": link.every,
            "snoozed": bool(link.snooze_of),
            "already_sent": not link.snooze_of and bool(link.starts_at) and not is_unsent(link),
            "calendar_closed": link.paused,
        }
    )


def _local(moment: datetime, zone: ZoneInfo) -> str:
    return f"{moment.astimezone(zone):%Y-%m-%d %H:%M}"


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
        "Change the title, time, place or description of an event, or of a part of a series. Read "
        "it with read_event first. Fields left out stay as they are. With scope following or all, "
        "start and end are the new ones of this event, and the others move by as much. It is saved "
        "at once, so ask first if the event, day or time is unclear. If it has guests, or other "
        "events of the series could lose something, or the series is too long to check, the user "
        "gets Confirm and Cancel buttons instead. Only a result that starts with Saved means "
        "that it was saved. You can't change guests, how often an event repeats, or which "
        "calendar it is in, and undo doesn't cover events.",
        ChangeEvent,
        "write",
        _change_event,
    ),
    Tool(
        "create_event_reminder",
        "Remind the user of an event in their calendar with a message. It follows the event if "
        "that moves, so use this and not create_reminder for anything in the calendar. Works for "
        "every event you can read, also one you can't change. Give minutes_before, or days_before "
        "and at. If they didn't say when, ask. For every event of a series, it goes on by itself.",
        CreateEventReminder,
        "write",
        _create_event_reminder,
    ),
    Tool(
        "delete_event",
        "Propose to delete an event, or a part of a series. Read it with read_event first. The "
        "user gets Delete and Keep buttons, with who will be emailed if it has guests, and it is "
        "deleted only if they tap Delete. So don't ask first, unless it is unclear which event "
        "they mean.",
        DeleteEvent,
        "write",
        _delete_event,
    ),
]
