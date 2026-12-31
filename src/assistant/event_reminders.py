"""When a reminder about a calendar event is due, and what it says. Nothing here calls Google.

All times are worked out in UTC, because Python ignores clock changes between two times of the
same zone.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from assistant.events import Event, known_zone, midnight, original_start, starts_at
from assistant.models import EventLink

LOOK_EVERY = timedelta(minutes=5)
PAUSED_LOOK = timedelta(hours=1)
WAIT_FOR_ORIGINAL = timedelta(minutes=1)
UNCHECKED = "I couldn't check whether the time is still right."
NOT_IN_TIME = "already started, and I didn't remind you in time."
ONLY = "event"  # the key in `announced` if the link is for one event


@dataclass(frozen=True)
class Step:
    """What to send and save. Without a link and a next look, the schedule is removed.

    If `sent` isn't empty, the first text is a reminder, and `sent` holds the IDs of its events,
    the soonest first. All other texts only say what happened, so they need no Done or Snooze.
    `said` holds the keys in `announced` of those that the texts are about, if the link stays.
    """

    texts: list[str]
    link: EventLink | None
    next_look: datetime | None  # always later than now
    sent: tuple[str, ...] = ()
    said: frozenset[str] = field(default=frozenset(), compare=False)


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
    return _remind_at(link, starts_at(event, zone).astimezone(UTC), event.all_day, zone)


def _remind_at(link: EventLink, start: datetime, all_day: bool, zone: ZoneInfo) -> datetime:
    if link.minutes_before is not None:
        return start - timedelta(minutes=link.minutes_before)
    day = start.astimezone(zone).date() - timedelta(days=link.days_before or 0)
    moment = _real(datetime.combine(day, link.at or time()), zone)
    return moment if all_day else min(moment, start)


def is_after_start(link: EventLink, event: Event, zone: ZoneInfo) -> bool:
    """Whether the chosen time of day comes after the start, which `remind_at` then uses instead."""
    start = starts_at(event, zone).astimezone(UTC)
    return not event.all_day and _remind_at(link, start, True, zone) > start


def first_to_wait_for(link: EventLink, now: datetime) -> datetime:
    """No event that starts before this still has its reminder to come."""
    if link.minutes_before is not None:
        return now + timedelta(minutes=link.minutes_before)
    return now + timedelta(days=link.days_before or 0)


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
    """Where to find the occurrences that `after_look` must get, wherever they are now.

    Each is a series ID and the original start that the occurrence has at present: in UTC, or a
    date if the series is all day. `series` is as for `after_look`. Nothing is there if the
    occurrence was cancelled. Around a clock change, one can be named with two times, and is at one
    of them. A link for one event that isn't in a series gives nothing.
    """
    if link.every:
        keys = set(link.announced)
        if is_unsent(link):
            keys.add(link.original_start)
    else:
        keys = {_planned_one(link, zone)} if link.series_id else set()
    present = {each.id: each for each in series}
    found = []
    for key in sorted(keys):
        if part := present.get(_part_of(link, key, series)):
            found += [(part.id, at) for at in _now_at(link, key, part, zone)]
    return found


def _now_at(link: EventLink, key: str, part: Event, zone: ZoneInfo) -> list[datetime | date]:
    planned = datetime.fromisoformat(key.partition(" ")[0])
    own = _own(part.zone, zone)
    base = _base(link, part.id, zone)
    if base is None:
        return [planned.date() if part.all_day else _real(planned, own)]
    first = _wall(part.start, own)
    if part.all_day:
        return [(first + (planned - base)).date()]
    # If the first one is in the hour that a clock change skips, the others may be an hour earlier.
    early = first - timedelta(hours=1)
    firsts = [first, early] if _wall(_real(early, own), own) == first else [first]
    return list(dict.fromkeys(_real(start + (planned - base), own) for start in firsts))


def follow_split(
    link: EventLink, first: Event, new_id: str, zone: ZoneInfo, series: Sequence[Event]
) -> EventLink:
    """For a link to a series, or to one event of it, that is split in two.

    From `first` on, the new series takes over. `first` is that occurrence as it is in the old
    series, and `series` is as it is before the split. The link can be saved before the split is
    made: as long as the new series isn't in the `series` given to the others, nothing changes.
    """
    return replace(link, split_off=link.split_off | {new_id: _place(link, first, zone, series)})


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
    - for one event: that event, also if it has started. In a series, it is the one that
      `expected_at` names, because it has a new ID if the series was moved or split. Empty if it is
      gone.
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
    absent = {
        key: start
        for key, start in link.announced.items()
        if key not in present and now < _close_of(link, start, zone)
    }
    if not live:
        texts = []
        if missed:
            texts = [f"{_too_late(missed, now, zone)} I removed its reminder."]
        elif absent or (_is_awaited(link, zone) and _known_key(link) not in present):
            texts = [_gone(link, now, zone)]
        return Step(texts, None, None)

    unsent = [f for f in live if f.start not in told]
    due = [f for f in unsent if f.remind <= now]
    waiting = [f for f in unsent if f.remind > now]
    texts = []
    if due:
        lines = [_reminder(_name(f, now, zone), f.event.place) for f in due]
        texts.append("\n".join(dict.fromkeys(lines)))
    if missed:
        texts.append(_too_late(missed, now, zone))

    said = {f.key: f.start for f in due}
    kept = {f.key: link.announced[f.key] for f in live if f.key in link.announced}
    announced = absent | kept | said
    # If the start announced for one is now that of another, it is kept there. That can replace a
    # start that a third one needs, and so on.
    while lost := [f for f in live if f.start in told - set(announced.values())]:
        announced |= {f.key: f.start for f in lost}

    shown = min(waiting, key=lambda f: f.remind) if waiting else live[-1]
    link = replace(_showing(link, shown), announced=announced, paused=False, looked_at=now)
    next_look = min([now + LOOK_EVERY, *(f.remind for f in waiting)])
    keys = frozenset(f.key for f in [*due, *missed])
    return Step(texts, link, next_look, tuple(f.event.id for f in due), keys)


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
    waits = is_unsent(link)
    if waits and now < link.remind_at:
        return Step([], link, min(next_look, link.remind_at))

    texts, sent, said = [], (), frozenset()
    name = _known_name(link, now, zone)
    if waits and now < _known_close(link, zone):
        texts = [f"{_reminder(name, link.place)}\n{UNCHECKED}"]
        sent, said = (link.event_id,), frozenset({_known_key(link)})
        link = replace(link, announced=link.announced | {_known_key(link): link.starts_at})
    if closed:
        paused = "is paused until I can open it again."
        if sent:
            texts = [f"{texts[0]}\nI can no longer open its calendar. This reminder {paused}"]
        else:
            texts = [f"I can no longer open the calendar of {name}. Its reminder {paused}"]
        link, next_look = replace(link, paused=True), now + PAUSED_LOOK
    return Step(texts, link, next_look, sent, said)


# Snoozed copies. Each is a link to one event, is sent once, and is first looked at when it is due.
# If the event moved or is gone, the reminder it was made from says so, if that still exists. The
# copy never ends without a text: it waits, and is removed when the original has said it. Which of
# them is handled first then makes no difference.


def one_of(
    link: EventLink, event: Event | None, zone: ZoneInfo, series: Sequence[Event] = ()
) -> EventLink:
    """A link to the one event that a reminder was just sent for.

    Without the event, because it couldn't be read, `link` is from `without_look` and shows it.
    The series and the splits stay as they are in `link`, also a split that isn't made yet. So of
    a link for every occurrence, `original_start` is the key.
    """
    link = replace(link, announced={}, paused=False)
    if event is None:
        return replace(link, every=False)
    if link.every:
        key = _key(link, event, zone, series)
        link = replace(link, every=False, event_id=event.id, original_start=key)
    return _showing(link, _find(link, [event], zone, ())[0])


def snooze(
    link: EventLink,
    events: Sequence[Event] | None,
    until: datetime,
    now: datetime,
    zone: ZoneInfo,
    original: EventLink | None,
) -> tuple[EventLink, datetime] | str | None:
    """What to save after a tap, and when to send it: at `until`, or at the start if sooner.

    A text says why there is nothing to wait for. None: the event should have started, but may have
    moved. `link` is from `one_of`, and `events` are None if they couldn't be read. `original` is
    the link of the reminder it comes from, if that still exists.
    """
    now = now.astimezone(UTC)
    left = False
    if events is None and original:
        # It may have been sent for a new time since the tapped message.
        told = original.announced.get(_key_in(original, link))
        link = replace(link, starts_at=told or link.starts_at)
    if events is not None:
        found = _find(link, events, zone, ())
        if not found:
            return _not_there(link, now, zone)
        left = _is_left_to(original, link.starts_at, found[0])
        link = _showing(link, found[0])
    # An all-day event has started at midnight, but is still worth a reminder during its day.
    over = _closes(link.starts_at, link.all_day, now - LOOK_EVERY, zone)
    start = link.starts_at if link.all_day and link.starts_at > now else over
    if over <= now:
        started = f"{_known_name(link, now, zone)} has already started."
        return None if events is None else started
    if left:
        return f"It has moved: {_known_name(link, now, zone)}. I'll remind you again for that."
    return link, min(until.astimezone(UTC), start)


def after_snooze(
    link: EventLink,
    events: Sequence[Event] | None,
    due: datetime,
    now: datetime,
    zone: ZoneInfo,
    original: EventLink | None,
    ending: bool = True,
) -> Step:
    """What to do with a snoozed copy that was due at `due`.

    It is sent, or waits for the original, which `is_settled` then tells apart. `ending` is only
    for an event that is gone: whether the next look will end the original, which then says so.
    The other arguments are as for `snooze`.
    """
    now = now.astimezone(UTC)
    told = link.announced.get(ONLY)  # the start that the owner knows, if the copy waited before
    waits, next_look = False, now + LOOK_EVERY
    found = None if events is None else _find(link, events, zone, ())
    if found is None:
        # What it knows was wrong already at the last look.
        waits = original is not None and told is not None
    elif not found:
        waits, next_look = original is not None and ending, now + WAIT_FOR_ORIGINAL
    else:
        closed = _closes(found[0].start, found[0].event.all_day, found[0].start, zone)
        # Long after that, the original isn't going to say it any more.
        waits = _is_left_to(original, told or link.starts_at, found[0])
        waits = waits and now < closed + 2 * PAUSED_LOOK
    if waits:
        link = replace(link, announced={ONLY: told or link.starts_at})
        return Step([], _showing(link, found[0]) if found else link, next_look)

    if found is not None and not found:
        known = replace(link, starts_at=told or link.starts_at)
        return Step([_not_there(known, now, zone)], None, None)
    if found:
        link = _showing(link, found[0])
    name = _known_name(link, now, zone)
    since = now - LOOK_EVERY if told else due.astimezone(UTC)
    if _closes(link.starts_at, link.all_day, since, zone) <= now:
        return Step([f"{name} has {NOT_IN_TIME}"], None, None)
    unchecked = f"\n{UNCHECKED}" if events is None else ""
    text = f"{_reminder(name, link.place)}{unchecked}"
    return Step([text], None, None, (found[0].event.id if found else link.event_id,))


def is_settled(
    link: EventLink,
    step: Step,
    copy: EventLink,
    events: Sequence[Event] | None,
    zone: ZoneInfo,
    series: Sequence[Event] = (),
) -> bool:
    """Whether a snoozed copy has nothing left to say after this step of its original.

    `link` is the original's from before the step. The rest is as it was given to `after_look`,
    and `events` are None after `without_look`.
    """
    key = _key_in(link, copy)
    if step.link:
        return key in step.said
    gone = events is not None and key not in {f.key for f in _find(link, events, zone, series)}
    return gone or bool(step.texts)


def said_at_the_end(link: EventLink, now: datetime, zone: ZoneInfo) -> str:
    """For a link that `after_look` ends without a text, if there is something to say.

    That is for `every`, and for an event that is gone while a snoozed copy of it waits.
    """
    if not link.every:
        return _gone(link, now, zone)
    return (
        f"{link.title or 'An event'} has no more events in this series, so I removed its "
        "reminder. If it goes on as a new series, ask me for a new one."
    )


def _key_in(original: EventLink, copy: EventLink) -> str:
    return copy.original_start if original.every else ONLY


def _is_left_to(original: EventLink | None, told: datetime | None, found: _Found) -> bool:
    """Whether it has moved since the owner was told, and the original will still say so."""
    if original is None or found.start == told:
        return False
    return found.start not in original.announced.values()


# Occurrences


def _find(
    link: EventLink, events: Sequence[Event], zone: ZoneInfo, series: Sequence[Event]
) -> list[_Found]:
    """In order of start."""
    found = {}
    for event in events:
        if event.cancelled:
            continue
        key = _key(link, event, zone, series)
        start = starts_at(event, zone).astimezone(UTC)
        remind = remind_at(link, event, zone)
        closes = _closes(start, event.all_day, remind, zone)
        found[key] = _Found(key, event, start, remind, closes)
    return sorted(found.values(), key=lambda f: f.start)


def _key(link: EventLink, event: Event, zone: ZoneInfo, series: Sequence[Event]) -> str:
    """When it was planned for, by the series' clock, when the link was made.

    So it stays the same if the occurrence is moved by hand, or if its series moves or is split.
    An old series can still have occurrences from the time on that belongs to the new one, because
    it wasn't ended or moved later. Those are others, and get the ID of their series as well.
    """
    return _place(link, event, zone, series) if link.every else ONLY


def _place(link: EventLink, event: Event, zone: ZoneInfo, series: Sequence[Event]) -> str:
    """The key it has, or would have, in a link for every occurrence."""
    planned = _planned(link, event, zone, series)
    # A series that was split off such others goes on with their ID.
    _, _, others = link.split_off.get(event.series_id, "").partition(" ")
    while _part_of(link, key := f"{planned} {others}".rstrip(), series) != event.series_id:
        others = f"{others} {event.series_id}".lstrip()
    return key


def _planned(link: EventLink, event: Event, zone: ZoneInfo, series: Sequence[Event]) -> str:
    """How long after its series' first start it is now, added to the first start in the link."""
    planned = original_start(event)
    part = next((each for each in series if each.id == event.series_id), None)
    base = _base(link, event.series_id, zone)
    if part is None or base is None:
        return _wall(planned, _own(link.series_zone, zone)).isoformat()
    return (base + _after_first(part.start, planned, _own(part.zone, zone))).isoformat()


def _planned_one(link: EventLink, zone: ZoneInfo) -> str:
    """The same for the event of a link for one."""
    # In a link from `one_of` it can be a key, which may name other series.
    start, _, others = link.original_start.partition(" ")
    planned = datetime.fromisoformat(start)
    own = _own(link.series_zone, zone)
    if base := _base(link, link.series_id, zone):
        planned = base + _after_first(datetime.fromisoformat(link.series_start), planned, own)
    return f"{_wall(planned, own).isoformat()} {others}".rstrip()


def _base(link: EventLink, id: str, zone: ZoneInfo) -> datetime | None:
    """The first start of a series, by the times of the keys."""
    text = link.split_off.get(id) or (link.series_start if id == link.series_id else "")
    if not text:
        return None
    return _wall(datetime.fromisoformat(text.partition(" ")[0]), _own(link.series_zone, zone))


def _after_first(first: datetime | date, planned: datetime | date, own: ZoneInfo) -> timedelta:
    """By the clock of the series' own zone, as Google moves and repeats them."""
    start, at = _wall(first, own), _wall(planned, own)

    # In the hour that a clock change skips, an event is later than its series says.
    def usual(day: datetime, clock: datetime) -> datetime:
        said = datetime.combine(day, clock.time())
        return said if _wall(_real(said, own), own) == day else day

    return usual(at, start) - usual(start, at)


def _part_of(link: EventLink, key: str, series: Sequence[Event]) -> str:
    """The ID of the series it belongs to: the last one split off before it that is there."""
    planned, _, others = key.partition(" ")
    begun = []
    for id in {each.id for each in series} & link.split_off.keys():
        start, _, of = link.split_off[id].partition(" ")
        if of == others and start <= planned:
            begun.append((start, id))
    return max(begun)[1] if begun else others.rpartition(" ")[2] or link.series_id


def _own(name: str, zone: ZoneInfo) -> ZoneInfo:
    return known_zone(name) or zone


def _wall(value: datetime | date, zone: ZoneInfo) -> datetime:
    """What a clock shows then, without a zone. A date is its midnight."""
    if not isinstance(value, datetime):
        return datetime.combine(value, time())
    return value.astimezone(zone).replace(tzinfo=None) if value.tzinfo else value


def _real(wall: datetime, zone: ZoneInfo) -> datetime:
    """A time skipped by a clock change moves forward by the hour that was skipped."""
    return wall.replace(tzinfo=zone).astimezone(UTC)


def _closes(start: datetime, all_day: bool, remind: datetime, zone: ZoneInfo) -> datetime:
    """The start, or for an all-day event the end of its first day.

    A reminder that is due just then still has a few minutes to be sent.
    """
    if all_day:
        start = midnight(start.astimezone(zone).date() + timedelta(days=1), zone).astimezone(UTC)
    return max(start, remind + LOOK_EVERY)


def _close_of(link: EventLink, start: datetime, zone: ZoneInfo) -> datetime:
    """For a start that was announced, of an event that is no longer there."""
    return _closes(start, link.all_day, _remind_at(link, start, link.all_day, zone), zone)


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


def is_unsent(link: EventLink) -> bool:
    if link.starts_at is None or link.remind_at is None:
        return False
    return link.starts_at not in link.announced.values()


def _known_close(link: EventLink, zone: ZoneInfo) -> datetime:
    return _closes(link.starts_at, link.all_day, link.remind_at, zone)


def _is_over(link: EventLink, now: datetime, zone: ZoneInfo) -> bool:
    """Whether the event it knows was announced and has started."""
    known = link.starts_at is not None and link.remind_at is not None
    return known and not is_unsent(link) and _known_close(link, zone) <= now


def _is_awaited(link: EventLink, zone: ZoneInfo) -> bool:
    """Whether the event it knows was still to be sent at the last look."""
    if link.looked_at is None:
        return True
    return is_unsent(link) and _known_close(link, zone) > link.looked_at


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


def _not_there(link: EventLink, now: datetime, zone: ZoneInfo) -> str:
    name = _known_name(link, now, zone)
    return f"I can't find {name} any more. It was probably cancelled or deleted."


def _gone(link: EventLink, now: datetime, zone: ZoneInfo) -> str:
    if link.every:
        title = link.title or "this series"
        return f"I can't find any more events of {title}, so I removed its reminder."
    return f"{_not_there(link, now, zone).removesuffix('.')}, so I removed its reminder."
