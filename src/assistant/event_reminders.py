"""When a reminder about a calendar event is due, and what it says. Nothing here calls Google.

All times are worked out in UTC, because Python ignores clock changes between two times of the
same zone.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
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
    moment = _real(datetime.combine(day, link.at or time()), zone).astimezone(UTC)
    return moment if event.all_day else min(moment, start.astimezone(UTC))


def skip_passed(
    link: EventLink,
    events: list[Event],
    now: datetime,
    zone: ZoneInfo,
    series: Sequence[Event] = (),
) -> EventLink:
    """For a new link for every occurrence, or one whose reminder time was changed.

    Occurrences whose reminder time has passed count as announced for the start they have now, so
    they are sent only if they move. `events` and `series` are as for `after_look`.
    """
    now = now.astimezone(UTC)
    passed = {
        f.key: f.start for f in _find(link, events, zone, series) if f.remind <= now < f.closes
    }
    return replace(link, announced=passed, looked_at=now)


def expected_at(
    link: EventLink, series: Sequence[Event], zone: ZoneInfo
) -> list[tuple[str, datetime | date]]:
    """Where to find the occurrences that `after_look` must get for `every`, wherever they are now.

    Each is a series ID and the original start that the occurrence has at present. `series` is as
    for `after_look`. Nothing is there if the occurrence was cancelled.
    """
    if not link.every:
        return []
    keys = set(link.announced)
    if _is_unsent(link):
        keys.add(link.original_start)
    present = {each.id: each for each in series}
    found = []
    for key in sorted(keys):
        if part := present.get(_part_of(link, key)):
            planned = datetime.fromisoformat(key) + _shift(link, part, zone)
            found.append((part.id, planned.date() if part.all_day else _real(planned, zone)))
    return found


def follow_split(
    link: EventLink, first: Event, new_id: str, zone: ZoneInfo, series: Sequence[Event]
) -> EventLink:
    """For every occurrence, when its series was split and a new one took over from `first`.

    `first` is that occurrence as it was in the old series, and `series` is as it was then too.
    From there on, only occurrences of the new series count, at whatever time they are.
    """
    return replace(link, split_off=link.split_off | {new_id: _key(link, first, zone, series)})


def after_look(
    link: EventLink,
    events: list[Event],
    now: datetime,
    zone: ZoneInfo,
    series: Sequence[Event] = (),
) -> Step:
    """What to do now that the events were read.

    `events` must be complete, because one that is missing counts as cancelled. Cancelled ones and
    repeats are ignored. In any order, it holds:
    - for one event: that event, also if it has started or if its series moved and it has a new ID.
      Empty if it is gone.
    - for `every`, occurrences and not the series itself, of `link.series_id` and of all in
      `link.split_off`:
      - every one that ends after `link.looked_at` (or after now if that is None), up to at least
        the first one whose reminder time is still to come;
      - every one that `expected_at` names, even if it has ended or lies further ahead. It may have
        been moved by hand, and would otherwise count as cancelled.
      Empty only if no occurrence is left.

    `series` is only for `every`: those series themselves as they are now, without any that are
    gone. Their starts tell whether they moved.
    """
    now = now.astimezone(UTC)
    found = _find(link, events, zone, series)
    told = set(link.announced.values())
    live = [f for f in found if now < f.closes]
    missed = _missed(link, [f for f in found if f.closes <= now and f.start not in told], zone)
    present = {f.key for f in found}
    # Cancelled after they were announced. They are kept, because they can be restored.
    absent = {k: at for k, at in link.announced.items() if k not in present and at > now}
    if not live:
        texts = []
        if missed:
            texts = [f"{_too_late(missed, now, zone)} I removed its reminder."]
        elif absent or _is_awaited(link, zone):
            texts = [_gone(link, now, zone)]
        return Step(texts, None, None)

    unsent = [f for f in live if f.start not in told]
    due = [f for f in unsent if f.remind <= now]
    waiting = [f for f in unsent if f.remind > now]
    texts = []
    if due:
        texts.append("\n".join(_reminder(_name(f, now, zone), f.event.place) for f in due))
    if missed:
        texts.append(_too_late(missed, now, zone))

    said = {f.key: f.start for f in due}
    kept = {f.key: link.announced[f.key] for f in live if f.key in link.announced}
    announced = absent | kept | said
    # In a series that moved by a day, the start announced for one can now be that of another.
    left = set(announced.values())
    announced |= {f.key: f.start for f in live if f.start in told - left}

    shown = min(waiting, key=lambda f: f.remind) if waiting else live[-1]
    link = replace(_showing(link, shown), announced=announced, paused=False, looked_at=now)
    next_look = min([now + LOOK_EVERY, *(f.remind for f in waiting)])
    return Step(texts, link, next_look, tuple(f.event.id for f in due))


def without_look(link: EventLink, now: datetime, zone: ZoneInfo, closed: bool) -> Step:
    """What to do if the events couldn't be read. `closed`: not until the owner does something.

    The schedule stays, because the event may have moved. Only a single event that was announced
    and has started since isn't kept for a calendar that may stay closed for good.
    """
    now = now.astimezone(UTC)
    if closed and not link.every and _is_over(link, now, zone):
        return Step([], None, None)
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


def _find(
    link: EventLink, events: Sequence[Event], zone: ZoneInfo, series: Sequence[Event]
) -> list[_Found]:
    """In order of start."""
    found = {}
    for event in events:
        key = _key(link, event, zone, series)
        # If a series was split but couldn't be ended, both have the later occurrences.
        if event.cancelled or (link.every and event.series_id != _part_of(link, key)):
            continue
        start = starts_at(event, zone).astimezone(UTC)
        remind = remind_at(link, event, zone)
        closes = _closes(start, event.all_day, remind, zone)
        found[key] = _Found(key, event, start, remind, closes)
    return sorted(found.values(), key=lambda f: f.start)


def _key(link: EventLink, event: Event, zone: ZoneInfo, series: Sequence[Event]) -> str:
    """The local time it was planned for when the link was made.

    So it stays the same if the occurrence is moved by hand, or if its series moves or is split.
    """
    if not link.every:
        return ONLY
    planned = _wall(original_start(event), zone)
    part = next((each for each in series if each.id == event.series_id), None)
    if part is None:
        return planned.isoformat()
    # In the hour that a clock change skips, the event is later than its series says.
    usual = datetime.combine(planned, _wall(original_start(part), zone).time())
    if _wall(_real(usual, zone), zone) == planned:
        planned = usual
    return (planned - _shift(link, part, zone)).isoformat()


def _starts(link: EventLink) -> dict[str, str]:
    """When the series, and those split off it, started by the times of the keys."""
    return {link.series_id: link.series_start} | link.split_off


def _shift(link: EventLink, part: Event, zone: ZoneInfo) -> timedelta:
    """How far a series has moved, by the clock, as all its occurrences do."""
    if not (start := _starts(link).get(part.id)):
        return timedelta()
    return _wall(original_start(part), zone) - _wall(datetime.fromisoformat(start), zone)


def _part_of(link: EventLink, key: str) -> str:
    """The ID of the series that an occurrence belongs to: the last one split off before it."""
    begun = [(start, id) for id, start in link.split_off.items() if start <= key]
    return max(begun)[1] if begun else link.series_id


def _wall(value: datetime | date, zone: ZoneInfo) -> datetime:
    """What a clock shows then, without a zone. A date is its midnight."""
    if not isinstance(value, datetime):
        return datetime.combine(value, time())
    return value.astimezone(zone).replace(tzinfo=None) if value.tzinfo else value


def _real(wall: datetime, zone: ZoneInfo) -> datetime:
    """A time skipped by a clock change moves forward by the hour that was skipped."""
    return wall.replace(tzinfo=zone).astimezone(UTC).astimezone(zone)


def _closes(start: datetime, all_day: bool, remind: datetime, zone: ZoneInfo) -> datetime:
    """The start, or for an all-day event the end of its first day.

    A reminder that is due just then still has a few minutes to be sent.
    """
    if all_day:
        start = midnight(start.astimezone(zone).date() + timedelta(days=1), zone).astimezone(UTC)
    return max(start, remind + LOOK_EVERY)


def _missed(link: EventLink, untold: list[_Found], zone: ZoneInfo) -> list[_Found]:
    """Those of the ones that have started which should have been sent.

    One that is going on since before the last look was announced or skipped then, unless the
    owner was told of another time or it was the next one.
    """
    awaited = {ONLY, *link.announced}
    if _is_awaited(link, zone):
        awaited.add(_known_key(link))
    since = link.looked_at
    return [f for f in untold if f.key in awaited or (since and f.closes > since)]


# What the link knows without a look


def _known_key(link: EventLink) -> str:
    return link.original_start if link.every else ONLY


def _is_unsent(link: EventLink) -> bool:
    if link.starts_at is None or link.remind_at is None:
        return False
    return link.starts_at not in link.announced.values()


def _known_close(link: EventLink, zone: ZoneInfo) -> datetime:
    return _closes(link.starts_at, link.all_day, link.remind_at, zone)


def _is_over(link: EventLink, now: datetime, zone: ZoneInfo) -> bool:
    """Whether the event it knows was announced and has started."""
    known = link.starts_at is not None and link.remind_at is not None
    return known and not _is_unsent(link) and _known_close(link, zone) <= now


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
