"""Calendar events, and the rules about their days and times. Nothing here calls Google."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

NO_TITLE = "(no title)"
# At least one of these is there unless Google shows only when the calendar is busy.
DETAILS = {"summary", "creator", "organizer"}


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
    has_extras: bool = False  # a video link or files

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    @property
    def cancelled(self) -> bool:
        return self.status == "cancelled"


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
        has_extras=any(item.get(k) for k in ("hangoutLink", "conferenceData", "attachments")),
    )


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
