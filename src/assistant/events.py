"""Calendar events, and the rules about their days and times. Nothing here calls Google."""

import hashlib
import json
from calendar import monthrange
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Literal
from zoneinfo import ZoneInfo

NO_TITLE = "(no title)"
QUOTED = 80  # the most characters of someone else's text in a sentence
# At least one of these is there unless Google shows only when the calendar is busy.
DETAILS = {"summary", "creator", "organizer"}
FREQUENCIES = {"day": "DAILY", "week": "WEEKLY", "month": "MONTHLY", "year": "YEARLY"}
WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
LOOKS = ("colorId", "visibility", "transparency")
USUAL_LOOKS = (None, "default", "opaque")
USUAL_LENGTH = timedelta(hours=1)


@dataclass(frozen=True)
class Event:
    """`start` and `end` are dates if it lasts all day, and `end` is then the real last day.

    A cancelled occurrence can have nothing but its IDs and original start.
    """

    calendar_id: str
    id: str
    etag: str
    title: str
    start: datetime | date
    end: datetime | date
    status: str = "confirmed"
    place: str = ""
    description: str = ""
    series_id: str = ""  # for an occurrence
    original_start: str = ""  # Google's text, for an occurrence
    rule: tuple[str, ...] = ()  # for a series itself
    zone: str = ""
    kind: str = "default"  # Google's eventType
    guests: tuple[str, ...] = ()  # without the calendar's own entry
    more_guests: bool = False  # Google left some out
    organiser: str = ""  # empty if it is the calendar itself, whose address is its ID
    own: bool = True
    declined: bool = False
    busy_only: bool = False
    extras: tuple[str, ...] = ()  # what identifies its video link and files
    looks: tuple[tuple[str, str], ...] = ()  # those of LOOKS that aren't the usual ones

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    @property
    def cancelled(self) -> bool:
        return self.status == "cancelled"

    @property
    def has_extras(self) -> bool:
        return bool(self.extras)

    @property
    def has_guests(self) -> bool:
        """Anyone but the calendar itself, also if Google doesn't say who."""
        return bool(self.guests or self.more_guests)


@dataclass(frozen=True)
class EventRepeat:
    """Without `until` or `count`, it never ends. `until` is the last day it can be on."""

    every: Literal["day", "week", "month", "year"]
    weekdays: tuple[int, ...] = ()  # Monday is 0; only for week, and empty means the start's
    until: date | None = None
    count: int | None = None


def from_google(calendar_id: str, item: dict) -> Event:
    original = item.get("originalStartTime", {})
    start = item.get("start", original)
    attendees = item.get("attendees", [])
    organizer = item.get("organizer", {"self": True})
    own = organizer.get("self", False)
    return Event(
        calendar_id=calendar_id,
        id=item["id"],
        etag=item.get("etag", ""),
        title=item.get("summary") or NO_TITLE,
        start=_time(start),
        end=_end(_time(start), item.get("end")),
        status=item.get("status", "confirmed"),
        place=item.get("location", ""),
        description=item.get("description", ""),
        series_id=item.get("recurringEventId", ""),
        original_start=original.get("dateTime") or original.get("date", ""),
        rule=tuple(item.get("recurrence", ())),
        zone=start.get("timeZone", ""),
        kind=item.get("eventType", "default"),
        guests=tuple(a.get("email", "") for a in attendees if not a.get("self")),
        more_guests=item.get("attendeesOmitted", False),
        organiser="" if own else organizer.get("displayName") or organizer.get("email", ""),
        own=own,
        declined=any(a.get("self") and a.get("responseStatus") == "declined" for a in attendees),
        busy_only=item.get("visibility") == "private" and not DETAILS & item.keys(),
        extras=_extras(item),
        looks=tuple((name, item[name]) for name in LOOKS if item.get(name) not in USUAL_LOOKS),
    )


def _extras(item: dict) -> tuple[str, ...]:
    """Without what Google may write differently for each occurrence, such as a signature."""
    found = [item.get("hangoutLink", "")]
    if meeting := item.get("conferenceData"):
        found.append(f"meeting {meeting.get('conferenceId', '')}")
        found += [entry.get("uri", "") for entry in meeting.get("entryPoints", [])]
    found += [f"file {file.get('fileUrl', '')}" for file in item.get("attachments", [])]
    return tuple(sorted(filter(None, found)))


def _time(value: dict) -> datetime | date:
    if "dateTime" in value:
        return datetime.fromisoformat(value["dateTime"])
    return date.fromisoformat(value["date"])


def _end(start: datetime | date, value: dict | None) -> datetime | date:
    if value is None:
        return start
    end = _time(value)
    if not isinstance(end, datetime):
        end -= timedelta(days=1)  # Google stores the day after the last one.
    # An event without a length would otherwise end before it starts.
    return max(start, end)


def version(event: Event, series: Event | None) -> str:
    """Changes when the event or its series does. `series` is None if it doesn't repeat."""
    etags = json.dumps([event.etag, series.etag if series else None])
    return hashlib.sha256(etags.encode()).hexdigest()[:16]


def why_read_only(event: Event) -> str:
    """Empty if Jarvis may change it."""
    # First, because such an event comes without its organiser and so looks like the owner's.
    if event.busy_only:
        return "Google shows only that the calendar is busy then, not the event itself."
    # An event made from Gmail can name a made-up organiser.
    if event.kind != "default":
        return "This kind of event can only be changed in Google Calendar."
    if not event.own:
        organiser = quoted(event.organiser) if event.organiser else "someone else"
        return f"It is organised by {organiser}, so it can only be changed in Google Calendar."
    return ""


def quoted(text: str) -> str:
    """For a sentence that Claude reads: on one line, short, and with a clear end."""
    line = " ".join(text.split()).replace('"', "'")
    return f'"{line[:QUOTED]}{"..." if len(line) > QUOTED else ""}"'


def without_ids(event: Event, ids: Sequence[str]) -> Event:
    """An event in one calendar can have another one as its organiser or guest."""
    names = {id.casefold(): f"calendar {number}" for number, id in enumerate(ids, 1)}

    def name(address: str) -> str:
        return names.get(address.casefold(), address)

    guests = tuple(name(guest) for guest in event.guests)
    return replace(event, organiser=name(event.organiser), guests=guests)


def original_start(event: Event) -> datetime | date:
    """When it was planned, also if it was moved by hand. Of a series, its first start."""
    text = event.original_start
    if not text:
        return event.start
    return datetime.fromisoformat(text) if "T" in text else date.fromisoformat(text)


def known_zone(name: str) -> ZoneInfo | None:
    """None if Google names none, or one that isn't known here."""
    try:
        return ZoneInfo(name) if name else None
    except KeyError, OSError, ValueError:
        return None


def midnight(day: date, zone: ZoneInfo) -> datetime:
    """When the day begins. Where a clock change skips midnight, that is an hour later."""
    return datetime.combine(day, time(), zone).astimezone(UTC).astimezone(zone)


def starts_at(event: Event, zone: ZoneInfo) -> datetime:
    """In local time. An event that lasts all day starts at local midnight."""
    if isinstance(event.start, datetime):
        return event.start.astimezone(zone)
    return midnight(event.start, zone)


def days_of(event: Event, zone: ZoneInfo) -> list[date]:
    """Every local day it touches. One that ends at midnight doesn't touch the day after."""
    first = starts_at(event, zone).date()
    last = event.end
    if isinstance(last, datetime):
        just_before = last.astimezone(UTC) - timedelta(microseconds=1)
        last = max(first, just_before.astimezone(zone).date())
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def show_when(event: Event, zone: ZoneInfo) -> str:
    """For example "2027-01-04 14:00-15:00" or "2027-01-04, all day", in local time."""
    if not isinstance(event.end, datetime):
        until = f" to {event.end}" if event.end != event.start else ""
        return f"{event.start}{until}, all day"
    start, end = starts_at(event, zone), event.end.astimezone(zone)
    until = f"-{end:%H:%M}" if start.date() == end.date() else f" to {end:%Y-%m-%d %H:%M}"
    return f"{start:%Y-%m-%d %H:%M}{until}"


# Writing. A ValueError here is fit to show the user.


def with_end(
    start: datetime | date, end: datetime | date | None
) -> tuple[datetime | date, datetime | date]:
    """Without an end, an event lasts an hour or one day. For all day, `end` is the last day."""
    if end is None:
        return start, _after(start, USUAL_LENGTH) if isinstance(start, datetime) else start
    if isinstance(start, datetime) and isinstance(end, datetime):
        # In UTC, because Python ignores clock changes between times of the same zone.
        fits = end.astimezone(UTC) > start.astimezone(UTC)
    elif isinstance(start, datetime) or isinstance(end, datetime):
        raise ValueError("The start and the end must both have a time, or both be only a day.")
    else:
        fits = end >= start
    if not fits:
        raise ValueError("The end must be after the start.")
    return start, end


def new_times(
    event: Event, start: datetime | date | None, end: datetime | date | None
) -> tuple[datetime | date, datetime | date]:
    """A new start alone keeps the length, unless the event starts or stops lasting all day."""
    if start is None:
        return with_end(event.start, end or event.end)
    if end is None and isinstance(start, datetime) != event.all_day:
        length = event.end - event.start
        end = _after(start, length) if isinstance(start, datetime) else start + length
        return start, end
    return with_end(start, end)


def _after(start: datetime, length: timedelta) -> datetime:
    """In real hours, also across a clock change."""
    return (start.astimezone(UTC) + length).astimezone(start.tzinfo)


def to_google_times(start: datetime | date, end: datetime | date, zone: str) -> dict[str, dict]:
    """For a change. None clears what the other kind of event uses."""
    if not isinstance(end, datetime):
        end += timedelta(days=1)  # Google stores the day after the last one.
    return {"start": _to_google_time(start, zone), "end": _to_google_time(end, zone)}


def _to_google_time(value: datetime | date, zone: str) -> dict[str, str | None]:
    if isinstance(value, datetime):
        return {"dateTime": value.isoformat(), "timeZone": zone, "date": None}
    return {"date": value.isoformat(), "dateTime": None, "timeZone": None}


def has_values(event: Event, body: dict) -> bool:
    """Whether the event is already as a change, in Google's form, would make it."""
    return all(_value(event, name) == _wanted(name, value) for name, value in body.items())


def _value(event: Event, name: str) -> object:
    fields = {
        "summary": event.title,
        "location": event.place,
        "description": event.description,
        "start": event.start,
        "end": event.end,
        "recurrence": _meaning(event.rule),
    }
    return fields[name]


def _wanted(name: str, value: str | dict | list[str]) -> object:
    if isinstance(value, list):
        return _meaning(value)
    if not isinstance(value, dict):
        return value
    time = _time({key: part for key, part in value.items() if part})
    if name == "end" and not isinstance(time, datetime):
        time -= timedelta(days=1)
    return time


def to_rule(repeat: EventRepeat, start: datetime | date) -> str:
    """Without "RRULE:". A `start` with a time must be in the owner's zone."""
    if repeat.until and repeat.count:
        raise ValueError("Give until or count, not both.")
    if repeat.weekdays and repeat.every != "week":
        raise ValueError("Weekdays are only for every week.")
    if repeat.weekdays and start.weekday() not in repeat.weekdays:
        raise ValueError("The event must start on one of its weekdays.")
    parts = [f"FREQ={FREQUENCIES[repeat.every]}"]
    if repeat.weekdays:
        codes = [WEEKDAY_CODES[day] for day in sorted(set(repeat.weekdays))]
        parts.append(f"BYDAY={','.join(codes)}")
    if repeat.count:
        parts.append(f"COUNT={repeat.count}")
    if repeat.until:
        parts.append(f"UNTIL={_last_moment(repeat.until, start)}")
    return ";".join(parts)


def _last_moment(until: date, start: datetime | date) -> str:
    """Google wants a time in UTC if the event has a time, and otherwise a date."""
    if not isinstance(start, datetime):
        if until < start:
            raise ValueError("The event would stop repeating before it starts.")
        return f"{until:%Y%m%d}"
    if until < start.date():
        raise ValueError("The event would stop repeating before it starts.")
    end = midnight(until + timedelta(days=1), start.tzinfo).astimezone(UTC) - timedelta(seconds=1)
    return f"{end:%Y%m%dT%H%M%SZ}"


# Rules of a series, as Google gives them: a line such as "RRULE:FREQ=WEEKLY;BYDAY=MO", and in
# some series more lines with single dates.


def is_rrule(line: str) -> bool:
    return line.upper().startswith("RRULE:")


def rule_parts(line: str) -> dict[str, str]:
    pairs = (part.partition("=") for part in line.upper().removeprefix("RRULE:").split(";"))
    return {name: value for name, _, value in pairs if name}


def _to_line(parts: dict[str, str]) -> str:
    return "RRULE:" + ";".join(f"{name}={value}" for name, value in parts.items())


def _meaning(rule: Sequence[str]) -> frozenset:
    """The same for rules that differ only in order, letter case or what is usual anyway."""
    lines = []
    for line in rule:
        if not is_rrule(line):
            lines.append(line.upper())
            continue
        parts = {"INTERVAL": "1", "WKST": "MO"} | rule_parts(line)
        lines.append(
            frozenset(
                (name, frozenset(part.removeprefix("+") for part in value.split(",")))
                for name, value in parts.items()
            )
        )
    return frozenset(lines)


def same_rule(one: Sequence[str], other: Sequence[str]) -> bool:
    return _meaning(one) == _meaning(other)


def end_before(rule: tuple[str, ...], start: datetime | date) -> tuple[str, ...]:
    """The series then has no event at `start` or later. Google wants the end in UTC."""
    if isinstance(start, datetime):
        until = f"{start.astimezone(UTC) - timedelta(seconds=1):%Y%m%dT%H%M%SZ}"
    else:
        until = f"{start - timedelta(days=1):%Y%m%d}"

    def end(line: str) -> str:
        parts = {name: v for name, v in rule_parts(line).items() if name not in ("COUNT", "UNTIL")}
        return _to_line(parts | {"UNTIL": until})

    return tuple(end(line) if is_rrule(line) else line for line in rule)


def has_end(rule: Sequence[str]) -> bool:
    """Whether a series stops by itself. Without a rule, it has only single dates."""
    return all({"COUNT", "UNTIL"} & rule_parts(line).keys() for line in rule if is_rrule(line))


def count_of(rule: tuple[str, ...]) -> int | None:
    counts = [rule_parts(line).get("COUNT") for line in rule if is_rrule(line)]
    return next((int(count) for count in counts if count), None)


def rest_of(rule: tuple[str, ...], used: int) -> tuple[str, ...]:
    """For the later part of a series, of which `used` dates came before."""

    def lower(line: str) -> str:
        parts = rule_parts(line)
        return _to_line(parts | {"COUNT": str(int(parts["COUNT"]) - used)})

    return tuple(
        lower(line) if is_rrule(line) and "COUNT" in rule_parts(line) else line for line in rule
    )


def shift_rule(
    rule: tuple[str, ...],
    days: int,
    start: datetime | date | None = None,
    shift: timedelta | None = None,
) -> tuple[str, ...] | None:
    """For a series that moves and keeps its number of events. None: can't be done safely.

    `start` is the one before the move, in the series' own zone. `shift` is by its clock, and is
    `days` if left out. An end date moves by it, or the last event could be lost or one more added.
    A series that starts on a day its rule doesn't name can't move: that start decides which weeks,
    months or years count, and others could count after the move.
    """
    if len(rule) != 1 or not is_rrule(rule[0]):
        return None
    parts = rule_parts(rule[0])
    if parts.keys() & {"BYHOUR", "BYMINUTE", "BYSECOND"}:
        return None
    if start is not None and not names_day(rule[0], start):
        return None
    changed = _shift_days(parts, days, start) if days else {}
    if changed is None:
        return None
    if until := parts.get("UNTIL"):
        zone = start.tzinfo if isinstance(start, datetime) else None
        try:
            changed["UNTIL"] = _shift_until(until, days, shift or timedelta(days), zone or UTC)
        except ValueError:
            return None
    return (_to_line(parts | changed),)


def names_day(line: str, day: datetime | date) -> bool:
    """Whether a rule allows this day. A part that it leaves out allows every day."""
    parts = rule_parts(line)
    last = monthrange(day.year, day.month)[1]
    try:
        months = [int(month) for month in parts.get("BYMONTH", str(day.month)).split(",")]
        days = [int(number) for number in parts.get("BYMONTHDAY", str(day.day)).split(",")]
        weekdays = [_weekday(code) for code in parts.get("BYDAY", "").split(",") if code]
    except ValueError:
        return False
    if day.month not in months or not {day.day, day.day - last - 1} & set(days):
        return False
    # Which one of the month it is, from the start and from the end. In a year it isn't checked.
    places = {0, (day.day - 1) // 7 + 1, -((last - day.day) // 7 + 1)}
    in_month = parts.get("FREQ") == "MONTHLY" or "BYMONTH" in parts
    return not weekdays or any(
        weekday == day.weekday() and (place in places or not in_month)
        for place, weekday in weekdays
    )


def _weekday(code: str) -> tuple[int, int]:
    """For example (2, 1) for 2TU. 0 is every one."""
    return int(code[:-2] or 0), WEEKDAY_CODES.index(code[-2:])


def _shift_until(until: str, days: int, shift: timedelta, zone: tzinfo) -> str:
    if "T" not in until:
        return f"{datetime.strptime(until, '%Y%m%d') + timedelta(days):%Y%m%d}"
    if not until.endswith("Z"):
        return f"{datetime.strptime(until, '%Y%m%dT%H%M%S') + shift:%Y%m%dT%H%M%S}"
    moment = datetime.strptime(until, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    # Without a zone in between, because the events move by the clock too.
    clock = moment.astimezone(zone).replace(tzinfo=None) + shift
    return f"{clock.replace(tzinfo=zone).astimezone(UTC):%Y%m%dT%H%M%SZ}"


def _shift_days(
    parts: dict[str, str], days: int, start: datetime | date | None
) -> dict[str, str] | None:
    """What changes in the rule. A rule that names no days takes them from the start."""
    named = parts.keys() - {"FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST"}
    match parts.get("FREQ"):
        case "DAILY" | "WEEKLY" if not named:
            return {}
        case "DAILY" | "WEEKLY" if named == {"BYDAY"}:
            return _shift_weekdays(parts, days)
        case "MONTHLY" | "YEARLY" if named <= {"BYMONTHDAY", "BYMONTH"}:
            return _shift_month_days(parts, days, start)
    return None


def _shift_weekdays(parts: dict[str, str], days: int) -> dict[str, str] | None:
    codes = parts["BYDAY"].split(",")
    if not set(codes) <= set(WEEKDAY_CODES) or parts.get("WKST", "MO") not in WEEKDAY_CODES:
        return None
    moved = [WEEKDAY_CODES.index(code) + days for code in codes]
    if parts["FREQ"] == "WEEKLY" and parts.get("INTERVAL", "1") != "1":
        # Days that end up in different weeks would no longer belong together.
        week_start = WEEKDAY_CODES.index(parts.get("WKST", "MO"))
        weeks = {((day - days - week_start) % 7 + days) // 7 for day in moved}
        if len(weeks) > 1:
            return None
    return {"BYDAY": ",".join(WEEKDAY_CODES[day % 7] for day in moved)}


def _shift_month_days(
    parts: dict[str, str], days: int, start: datetime | date | None
) -> dict[str, str] | None:
    """Only between days that every such month has, or some months would be skipped."""
    named = parts.get("BYMONTHDAY")
    if named is None and start is None:
        return None
    last = 28
    if parts["FREQ"] == "YEARLY" and start and not {"BYMONTH", "BYMONTHDAY"} & parts.keys():
        last = 28 if start.month == 2 else monthrange(start.year, start.month)[1]
    try:
        old = [int(day) for day in named.split(",")] if named else [start.day]
    except ValueError:
        return None
    if any(not (1 <= day <= last and 1 <= day + days <= last) for day in old):
        return None
    return {"BYMONTHDAY": ",".join(str(day + days) for day in old)} if named else {}
