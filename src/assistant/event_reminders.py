"""When a reminder about a calendar event is due, and what it says. Nothing here calls Google.

All times are worked out in UTC, because Python ignores clock changes between two times of the
same zone.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from assistant.events import Event, midnight, original_start, starts_at
from assistant.models import EventLink

LOOK_EVERY = timedelta(minutes=5)
PAUSED_LOOK = timedelta(hours=1)
UNCHECKED = "I couldn't check whether the time is still right."
NOT_IN_TIME = "already started, and I didn't remind you in time."
ONLY = "event"  # the key in `announced` if the link is for one event


@dataclass(frozen=True)
class Step:
    """What to send and save. Without a link and a next look, the schedule is removed.

    If `sent` isn't empty, the first text is a reminder, and `sent` holds the IDs of its events,
    the soonest first. All other texts only say what happened, so they need no Done or Snooze.
    """

    texts: list[str]
    link: EventLink | None
    next_look: datetime | None  # always later than now
    sent: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Found:
    """An event that isn't cancelled. `closes` is when it is too late to remind of it."""

    key: str
    event: Event
    start: datetime
    remind: datetime
    closes: datetime


def remind_at(link: EventLink, event: Event, zone: ZoneInfo) -> datetime:
    """Of an event with a time, never later than its start, or a move could make it useless."""
    start = starts_at(event, zone)
    if link.minutes_before is not None:
        return start.astimezone(UTC) - timedelta(minutes=link.minutes_before)
    day = start.date() - timedelta(days=link.days_before or 0)
    moment = datetime.combine(day, link.at or time(), zone).astimezone(UTC)
    return moment if event.all_day else min(moment, start.astimezone(UTC))


def skip_passed(link: EventLink, events: list[Event], now: datetime, zone: ZoneInfo) -> EventLink:
    """For a new link for every occurrence, or one whose reminder time was changed.

    Occurrences whose reminder time has passed count as announced for the start they have now, so
    they are sent only if they move. `events` is as for `after_look`.
    """
    now = now.astimezone(UTC)
    passed = {f.key: f.start for f in _find(link, events, zone) if f.remind <= now < f.closes}
    return replace(link, announced=passed, looked_at=now)


def after_look(link: EventLink, events: list[Event], now: datetime, zone: ZoneInfo) -> Step:
    """What to do now that the events were read.

    `events` must be complete, because one that is missing counts as cancelled. Cancelled ones are
    ignored. In any order, it holds:
    - for one event: that event, also if it has started or if its series moved and it has a new ID.
      Empty if it is gone.
    - for `every`: the occurrences, not the series itself, that end after `link.looked_at` (or
      after now if that is None). That covers the announced ones that still exist and those that
      started since. Later ones can be left out, but not before the first one whose reminder time
      is still to come. Empty only if no occurrence is left.
    """
    now = now.astimezone(UTC)
    found = _find(link, events, zone)
    announced = _with_new_keys(link.announced, found)
    live = [f for f in found if now < f.closes]
    missed = _missed(link, [f for f in found if f.closes <= now], announced, zone)
    present = {f.key for f in found}
    # Announced, but cancelled, or with a new key since their series moved.
    absent = {key for key, start in announced.items() if key not in present and start > now}
    if not live:
        texts = []
        if missed:
            texts = [f"{_too_late(missed, now, zone)} I removed its reminder."]
        elif absent or _is_awaited(link, zone):
            texts = [_gone(link, now, zone)]
        return Step(texts, None, None)

    unsent = [f for f in live if announced.get(f.key) != f.start]
    due = [f for f in unsent if f.remind <= now]
    waiting = [f for f in unsent if f.remind > now]
    texts = []
    if due:
        texts.append("\n".join(_reminder(_name(f, now, zone), f.event.place) for f in due))
    if missed:
        texts.append(_too_late(missed, now, zone))

    # The absent ones are kept in case that is taken back. But an occurrence announced under a new
    # key may be one of them, and if it then moves back, the owner must hear the old start again.
    kept = {f.key for f in live}
    if all(f.key in announced for f in due):
        kept |= absent
    announced = {key: start for key, start in announced.items() if key in kept}
    announced |= {f.key: f.start for f in due}

    shown = min(waiting, key=lambda f: f.remind) if waiting else live[-1]
    link = replace(_showing(link, shown), announced=announced, paused=False, looked_at=now)
    next_look = min([now + LOOK_EVERY, *(f.remind for f in waiting)])
    return Step(texts, link, next_look, tuple(f.event.id for f in due))


def without_look(link: EventLink, now: datetime, zone: ZoneInfo, closed: bool) -> Step:
    """What to do if the events couldn't be read. `closed`: not until the owner does something.

    The schedule always stays, because the event may have moved.
    """
    now = now.astimezone(UTC)
    if link.paused:
        return Step([], link, now + PAUSED_LOOK)
    next_look = now + LOOK_EVERY
    waits = _is_unsent(link)
    if waits and now < link.remind_at:
        return Step([], link, min(next_look, link.remind_at))

    texts, sent = [], ()
    name = _known_name(link, now, zone)
    if waits and now < _known_close(link, zone):
        texts = [f"{_reminder(name, link.place)}\n{UNCHECKED}"]
        sent = (link.event_id,)
        link = replace(link, announced=link.announced | {_known_key(link): link.starts_at})
    if closed:
        paused = "is paused until I can open it again."
        if sent:
            texts = [f"{texts[0]}\nI can no longer open its calendar. This reminder {paused}"]
        else:
            texts = [f"I can no longer open the calendar of {name}. Its reminder {paused}"]
        link, next_look = replace(link, paused=True), now + PAUSED_LOOK
    return Step(texts, link, next_look, sent)


# Occurrences


def _find(link: EventLink, events: Iterable[Event], zone: ZoneInfo) -> list[_Found]:
    """In order of start."""
    found = []
    for event in events:
        if event.cancelled:
            continue
        start = starts_at(event, zone).astimezone(UTC)
        remind = remind_at(link, event, zone)
        closes = _closes(start, event.all_day, remind, zone)
        found.append(_Found(_key(link, event), event, start, remind, closes))
    return sorted(found, key=lambda f: f.start)


def _key(link: EventLink, event: Event) -> str:
    """The time it was planned for, which stays if it is moved by hand.

    Its ID would also change when the series is split without any new times.
    """
    if not link.every:
        return ONLY
    planned = original_start(event)
    if isinstance(planned, datetime):
        planned = planned.astimezone(UTC)
    return planned.isoformat()


def _closes(start: datetime, all_day: bool, remind: datetime, zone: ZoneInfo) -> datetime:
    """The start, or for an all-day event the end of its first day.

    A reminder that is due just then still has a few minutes to be sent.
    """
    if all_day:
        start = midnight(start.astimezone(zone).date() + timedelta(days=1), zone).astimezone(UTC)
    return max(start, remind + LOOK_EVERY)


def _with_new_keys(announced: dict[str, datetime], found: list[_Found]) -> dict[str, datetime]:
    """An occurrence with a new key, but at a start already announced, isn't announced again."""
    announced = dict(announced)
    gone = announced.keys() - {f.key for f in found}
    for f in found:
        if announced.get(f.key) == f.start:
            continue
        if old := next((key for key in gone if announced[key] == f.start), None):
            gone.remove(old)
            announced[f.key] = announced.pop(old)
    return announced


def _missed(
    link: EventLink, passed: list[_Found], announced: dict[str, datetime], zone: ZoneInfo
) -> list[_Found]:
    """Those that have started and should have been sent.

    One that is going on since before the last look was announced or skipped then.
    """
    awaited = {ONLY, *announced}
    if _is_awaited(link, zone):
        awaited.add(_known_key(link))
    since = link.looked_at
    return [
        f
        for f in passed
        if announced.get(f.key) != f.start and (f.key in awaited or (since and f.closes > since))
    ]


# What the link knows without a look


def _known_key(link: EventLink) -> str:
    return link.original_start if link.every else ONLY


def _is_unsent(link: EventLink) -> bool:
    if link.starts_at is None or link.remind_at is None:
        return False
    return link.announced.get(_known_key(link)) != link.starts_at


def _known_close(link: EventLink, zone: ZoneInfo) -> datetime:
    return _closes(link.starts_at, link.all_day, link.remind_at, zone)


def _is_awaited(link: EventLink, zone: ZoneInfo) -> bool:
    """Whether the event it knows was still to be sent at the last look."""
    if link.looked_at is None:
        return True
    return _is_unsent(link) and _known_close(link, zone) > link.looked_at


def _showing(link: EventLink, found: _Found) -> EventLink:
    event = found.event
    if link.every:
        link = replace(link, event_id=event.id, original_start=found.key)
    return replace(
        link,
        title=event.title,
        place=event.place,
        starts_at=found.start,
        all_day=event.all_day,
        remind_at=found.remind,
    )


# Texts


def _named(title: str, start: datetime, all_day: bool, now: datetime, zone: ZoneInfo) -> str:
    """For example "Dentist at 14:00", with the date if that isn't today."""
    local = start.astimezone(zone)
    if all_day:
        return f"{title} on {local:%Y-%m-%d}"
    date = "" if local.date() == now.astimezone(zone).date() else f" on {local:%Y-%m-%d}"
    return f"{title}{date} at {local:%H:%M}"


def _name(found: _Found, now: datetime, zone: ZoneInfo) -> str:
    return _named(found.event.title, found.start, found.event.all_day, now, zone)


def _known_name(link: EventLink, now: datetime, zone: ZoneInfo) -> str:
    title = link.title or "an event"
    if link.starts_at is None:
        return title
    return _named(title, link.starts_at, link.all_day, now, zone)


def _reminder(name: str, place: str) -> str:
    return f"Reminder: {name}, {place}" if place else f"Reminder: {name}"


def _too_late(missed: list[_Found], now: datetime, zone: ZoneInfo) -> str:
    """One text for all, because a row of messages about the past helps nobody."""
    last = missed[-1]
    if len(missed) == 1:
        return f"{_name(last, now, zone)} has {NOT_IN_TIME}"
    when = _named("", last.start, last.event.all_day, now, zone)
    many = f"{len(missed)} events of {last.event.title} have {NOT_IN_TIME}"
    return f"{many} The last was{when}."


def _gone(link: EventLink, now: datetime, zone: ZoneInfo) -> str:
    if link.every:
        title = link.title or "this series"
        return f"I can't find any more events of {title}, so I removed its reminder."
    name = _known_name(link, now, zone)
    return (
        f"I can't find {name} any more. It was probably cancelled or deleted, "
        "so I removed its reminder."
    )
