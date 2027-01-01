"""Changing more than one event of a series: what is sent, what can be lost, and how it is said.

Nothing here calls Google. A ValueError is fit to show the user.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from assistant.events import (
    NO_TITLE,
    Event,
    is_rrule,
    known_zone,
    names_day,
    original_start,
    rest_of,
    shift_rule,
    show_when,
    to_google_times,
)

type Scope = Literal["this", "following", "all"]

LISTED = 5  # of the events that were changed one by one
ELSEWHERE = "Google Calendar can do it."
CANNOT_MOVE = f"The way this series repeats can't be moved like that safely here. {ELSEWHERE}"
CANNOT_SPLIT = f"The way this series repeats can't be split safely here. {ELSEWHERE}"
CANNOT_COUNT = (
    "This series ends after a number of events, and I couldn't count those before this one. So "
    f"it can't be split safely here. {ELSEWHERE}"
)
OTHER_KIND = f"A series can't be switched between all day and a time here. {ELSEWHERE}"
GUESTS_SPLIT = (
    "It has guests. Changing this and the following events makes a new series, and I can't add "
    f"the guests to it. {ELSEWHERE} I can change this one event or all of them."
)
NO_UNDO = "This includes past events, and there is no undo."
BY_PLAN = "This goes by the dates that events were planned for, not those they were moved to."
NOT_COPIED = "Notifications set in Google Calendar aren't copied to the new part."
# For Claude and for the user, after a split that changed the later events. `Followers` sees to it.
REMINDERS_FOLLOW = (
    "Any event reminders set here for the changed events follow the new series by themselves and "
    "need no change."
)


@dataclass(frozen=True)
class Risks:
    """What happens beyond the request itself. Shown before a tap, and compared after it."""

    changed: tuple[Event, ...] = ()  # one by one, so that they lose that
    # Moved by hand to the other side of a split, which goes by the dates they were planned for:
    gone_too: tuple[Event, ...] = ()  # to before it
    left: tuple[Event, ...] = ()  # to after it
    cut_off: bool = False  # there may be more of all this
    extras: bool = False  # a video link or files that a new series won't have
    guests: tuple[str, ...] = ()
    more_guests: bool = False

    @property
    def tell(self) -> bool:
        return bool(self.guests or self.more_guests)

    @property
    def by_plan(self) -> bool:
        """Whether a split has, or may have, events that are now on its other side."""
        return bool(self.gone_too or self.left or self.cut_off)

    @property
    def need_a_tap(self) -> bool:
        return self != Risks()

    @property
    def mark(self) -> str:
        """Differs if anything does. A hash, because it is stored and guests have addresses."""
        events = [
            sorted(
                [e.id, e.status, str(e.start), str(e.end), e.title, e.place, e.description]
                + [str(e.looks), str(e.extras)]
                for e in group
            )
            for group in (self.changed, self.gone_too, self.left)
        ]
        about = [events, self.cut_off, self.extras, sorted(self.guests), self.more_guests]
        return hashlib.sha256(json.dumps(about).encode()).hexdigest()[:16]


def part_of(event: Event, series: Event, scope: Scope) -> Scope:
    """From the first event on is all of them."""
    if scope == "following" and original_start(event) == series.start:
        return "all"
    return scope


def split_at(event: Event, zone: ZoneInfo) -> str:
    """The original start in local time, as ISO text."""
    start = original_start(event)
    return (start.astimezone(zone) if isinstance(start, datetime) else start).isoformat()


def can_end(rule: Sequence[str]) -> bool:
    """Single extra dates could be after the new end."""
    kinds = {line.partition(":")[0].partition(";")[0].upper() for line in rule}
    return "RRULE" in kinds and kinds <= {"RRULE", "EXDATE"}


def changed_alone(event: Event, series: Event, zone: ZoneInfo) -> bool:
    """Whether an occurrence was cancelled or changed by hand."""
    if event.cancelled or event.start != original_start(event):
        return True
    own = known_zone(series.zone) or zone
    # By the clock too, because a night can have a clock change.
    if event.end - event.start != series.end - series.start and _length(event, own) != _length(
        series, own
    ):
        return True
    return _details(event) != _details(series)


def _details(event: Event) -> tuple:
    return (
        event.title,
        event.place,
        event.description,
        event.status,
        event.looks,
        event.extras,  # the same for every occurrence if they come from the series
        set(event.guests),
        event.more_guests,
    )


def is_planned(event: Event, series: Event) -> bool:
    """False for an ID from before the series moved, which Google can still list as cancelled."""
    if not event.cancelled:
        return True
    start = original_start(event)
    if not isinstance(start, datetime) or not isinstance(series.start, datetime):
        return isinstance(start, datetime) == isinstance(series.start, datetime)
    own = known_zone(series.zone)
    if own is None:
        return True
    return start.astimezone(own).time() == series.start.astimezone(own).time()


# What is sent


def change_body(
    event: Event,
    series: Event,
    scope: Scope,
    texts: dict[str, str],
    start: datetime | date | None,
    end: datetime | date | None,
    zone: ZoneInfo,
    used: int = 0,
) -> dict[str, Any]:
    """In Google's form: for "all" the change to the series, for "following" the new series.

    `start` and `end` are the new ones of `event`, which can be the series itself. The others move
    by as much, by the clock of the series' own zone. `used` dates came before `event`.
    """
    splits = scope == "following"
    if splits and (len(series.rule) != 1 or not is_rrule(series.rule[0])):
        raise ValueError(CANNOT_SPLIT)
    own = known_zone(series.zone) or zone
    if series.zone and own.key != series.zone:
        raise ValueError(f"The series has a time zone that I don't know. {ELSEWHERE}")
    planned = original_start(event)
    if any(t is not None and isinstance(t, datetime) == series.all_day for t in (start, end)):
        raise ValueError(OTHER_KIND)
    if end is not None and start is None and event.start != planned:
        raise ValueError("This event was moved by hand, so give start too.")
    was = _clock(planned, own)
    now = _clock(start, own) if start is not None else was
    length = _length(series, own)
    new_length = _clock(end, own) - now if end is not None else length
    if new_length < timedelta() or (end is not None and not new_length and not series.all_day):
        raise ValueError("The end must be after the start.")
    shift = now - was
    if not (texts or shift or new_length != length):
        raise ValueError("The series already has that time.")

    first = _clock(planned if splits else series.start, own)
    if splits and not names_day(series.rule[0], first):
        raise ValueError(CANNOT_SPLIT)  # Other weeks, months or years could count from there.
    rule = rest_of(series.rule, used) if splits else series.rule
    if shift:
        moved = shift_rule(rule, (_day(now) - _day(was)).days, _at(first, own), shift)
        if moved is None:
            raise ValueError(CANNOT_MOVE)
        rule = moved
    new_start = _at(first + shift, own)
    times = to_google_times(new_start, _at(first + shift + new_length, own), own.key)
    if splits:
        return _new_series(series, texts, times, rule)
    body: dict[str, Any] = dict(texts)
    if shift:
        body |= times
        if rule != series.rule:
            body["recurrence"] = list(rule)
    elif new_length != length:
        body["end"] = times["end"]
    return body


def _new_series(
    series: Event, texts: dict[str, str], times: dict[str, dict], rule: tuple[str, ...]
) -> dict[str, Any]:
    """Like the old one, except for guests, a video link, files and notifications."""
    old = {
        "summary": "" if series.title == NO_TITLE else series.title,
        "location": series.place,
        "description": series.description,
        "status": series.status,
    }
    fields = old | dict(series.looks) | texts
    filled = {name: value for name, value in fields.items() if value}
    for name, time in times.items():
        filled[name] = {key: value for key, value in time.items() if value}
    return filled | {"recurrence": list(rule)}


def times_after(
    event: Event, series: Event, scope: Scope, body: dict[str, Any], zone: ZoneInfo
) -> tuple[Event, Event]:
    """The event as the series plans it, before and after the change."""
    own = known_zone(series.zone) or zone
    planned = _clock(original_start(event), own)
    first = planned if scope == "following" else _clock(series.start, own)
    before = replace(event, start=_at(planned, own), end=_at(planned + _length(series, own), own))

    def moved(name: str, old: datetime | date) -> datetime | date:
        time = body.get(name)
        if not time:
            return old
        if time.get("dateTime"):
            new = _clock(datetime.fromisoformat(time["dateTime"]), own)
        else:
            new = date.fromisoformat(time["date"]) - timedelta(days=1 if name == "end" else 0)
        return _at(planned + (new - first), own)

    return before, replace(before, start=moved("start", before.start), end=moved("end", before.end))


# By the clock: without a zone, so that a clock change makes no difference.


def _clock(value: datetime | date, zone: ZoneInfo) -> datetime | date:
    if isinstance(value, datetime):
        return value.astimezone(zone).replace(tzinfo=None)
    return value


def _at(value: datetime | date, zone: ZoneInfo) -> datetime | date:
    return value.replace(tzinfo=zone) if isinstance(value, datetime) else value


def _length(event: Event, zone: ZoneInfo) -> timedelta:
    return _clock(event.end, zone) - _clock(event.start, zone)


def _day(value: datetime | date) -> date:
    return value.date() if isinstance(value, datetime) else value


# What is said


def show_part(series: Event, event: Event, scope: Scope, zone: ZoneInfo) -> str:
    if scope == "all":
        return f"{series.title}, first {show_when(series, zone)}"
    before, _ = times_after(event, series, scope, {}, zone)
    return f"{series.title}, from {show_when(before, zone)}"


def warnings(risks: Risks, event: Event, zone: ZoneInfo, only_texts: bool = False) -> list[str]:
    """Without the guests. A split is from the original start of `event` on.

    `only_texts` is for a change that leaves alone what was changed by hand.
    """
    lines, split = [], _show_planned(event, zone)
    if risks.changed:
        lines.append(
            "These were changed or cancelled one by one. They can lose their own time and details, "
            "and cancelled ones can come back:"
        )
        lines += _list(risks.changed, zone)
    elif risks.gone_too:  # Otherwise they are among the changed ones.
        lines += [f"These are now dated before {split}, but go too:", *_list(risks.gone_too, zone)]
    if risks.left:
        lines.append(f"These are now dated after {split}, but stay as they are:")
        lines += _list(risks.left, zone)
    if risks.cut_off:
        hidden = "guests" if only_texts else "guests, or events changed by hand,"
        lines.append(
            f"The series is too long to check all of it, so there may be {hidden} that aren't "
            "shown."
        )
        if not risks.tell:  # Otherwise Google is asked to email all guests.
            lines.append("Guests that aren't shown won't be emailed.")
    if risks.extras:
        lines.append("The new part won't have the video link or files.")
    return lines


def _list(events: Sequence[Event], zone: ZoneInfo) -> list[str]:
    lines = [f"- {_show_changed(event, zone)}" for event in events[:LISTED]]
    more = len(events) - LISTED
    return [*lines, f"- and {more} more"] if more > 0 else lines


def _show_planned(event: Event, zone: ZoneInfo) -> str:
    planned = original_start(event)
    if isinstance(planned, datetime):
        return f"{planned.astimezone(zone):%Y-%m-%d %H:%M}"
    return str(planned)


def _show_changed(event: Event, zone: ZoneInfo) -> str:
    was = _show_planned(event, zone)
    if event.cancelled:
        return f"{was}, cancelled"
    if event.start != original_start(event):
        return f"{show_when(event, zone)}, moved from {was}"
    return f"{show_when(event, zone)}, with its own details"


def split_result(title: str, day: str, saved: str) -> str:
    """For a split of which not everything is done, or known to be."""
    if saved == "unknown":
        return (
            f"I couldn't confirm whether the new series {title} from {day} on was made. The old "
            f"series wasn't changed, so both may be in the calendar from {day}. Please check the "
            "calendar."
        )
    made = f"The new series {title} from {day} on was made, but"
    if saved == "both":
        return (
            f"{made} the old one wasn't ended. Both are in the calendar from {day}. Please delete "
            f"the old one from {day} on."
        )
    if saved == "old_gone":
        return (
            f"The new series {title} from {day} on was made. In the meantime the old one is gone "
            f"from the calendar, so the events before {day} are gone too."
        )
    return (
        f"{made} I couldn't confirm that the old one was ended. Both may be in the calendar from "
        f"{day}. Please check the calendar."
    )
