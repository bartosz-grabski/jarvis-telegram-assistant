"""Records shared by the store and the services. All datetimes are timezone-aware."""

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Literal

type EditStatus = Literal["writing", "applied", "undone", "failed", "unknown", "skipped"]
type RequestStatus = Literal["waiting", "approved", "cancelled"]
type RunStatus = Literal["running", "done", "failed", "stopped"]


@dataclass
class RowLabel:
    """A cell outside an edit and its text, to tell later whether the row has moved."""

    cell: str
    text: str


@dataclass
class CellChange:
    cell: str
    expected: str
    new: str


@dataclass
class EditRecord:
    """One changed cell. Cells changed together share a group_id.

    `skipped`: the user chose to leave it as it is, so undo goes past it.
    """

    id: str
    run_id: str
    group_id: str
    file_id: str
    file_name: str
    tab: str
    cell: str
    old_raw: str
    new_input: str
    new_raw: str | None
    status: EditStatus
    at: datetime
    old_shown: str | None = None  # None if it wasn't recorded
    row: RowLabel | None = None  # None if the row had no other text


@dataclass
class PendingEdit:
    """An edit waiting for Approve or Cancel. Each change's `expected` is the text shown."""

    id: str
    file_id: str
    file_name: str
    tab: str
    changes: list[CellChange]
    expires_at: datetime
    status: RequestStatus = "waiting"
    rows: list[RowLabel] = field(default_factory=list)  # one for each changed row with other text
    formulas: dict[str, str] = field(default_factory=dict)  # by cell, as shown for approval
    filled: list[str] = field(default_factory=list)  # cells that another cell's formula fills
    claimed_at: datetime | None = None  # set until the work of a claimed button is finished


@dataclass
class PendingFile:
    """A new sheet waiting for Create or Change."""

    id: str
    name: str
    headers: list[str]
    expires_at: datetime
    status: RequestStatus = "waiting"
    claimed_at: datetime | None = None
    failed_taps: list[str] = field(default_factory=list)  # as for PendingEvent


@dataclass
class PendingEvent:
    """A change or deletion of an event, waiting for Confirm or Delete, or for Cancel or Keep.

    `version` is of the event and its series as shown. `body` is Google's, and empty to delete. For
    a change to "following", it is the whole new series.
    """

    id: str
    action: Literal["change", "delete"]
    scope: Literal["this", "following", "all"]
    calendar_id: str
    event_id: str
    version: str
    title: str
    body: dict[str, Any]
    tell: bool  # Google emails the guests
    expires_at: datetime
    status: RequestStatus = "waiting"
    claimed_at: datetime | None = None
    # Telegram's IDs of taps that did nothing. It can deliver one again, which must not count.
    failed_taps: list[str] = field(default_factory=list)
    # For more than one event of a series:
    series_id: str = ""
    split: str = ""  # for "following", the original start of its first event, in local time
    risks: str = ""  # the mark of what the message warned about
    by_plan: bool = False  # events may have been moved by hand to the other side of the split

    @property
    def labels(self) -> tuple[str, str]:
        """Of the button that does it, and of the one that doesn't."""
        return ("Delete", "Keep") if self.action == "delete" else ("Confirm", "Cancel")


@dataclass
class Run:
    id: str
    trigger: str
    status: RunStatus
    started_at: datetime
    step: str = ""
    stop_requested: bool = False
    request: str = ""  # shortened
    actions: list[str] = field(default_factory=list)  # what it completed outside the sheets
    # What it may have saved in the calendar, in words, until it is known. Empty if nothing.
    unsure: str = ""


@dataclass
class Reply:
    """An answer Telegram didn't accept, to be sent again from due_at."""

    id: str
    text: str
    at: datetime
    due_at: datetime


@dataclass
class Conversation:
    id: str
    prompt_version: str
    last_used_at: datetime
    messages: list[dict] = field(default_factory=list)


@dataclass
class Prompt:
    """One set of choice buttons."""

    id: str
    options: list[str]
    expires_at: datetime
    used: bool = False
    question: str = ""
    request: str = ""  # the user's message that led to the question


@dataclass
class Repeat:
    """`at` is the owner's local time. `weekdays` (Monday is 0) is for "week", `day` for "month"."""

    every: Literal["day", "week", "month"]
    at: time
    weekdays: list[int] = field(default_factory=list)
    day: int | None = None


@dataclass
class SheetCheck:
    """Columns are letters. Rows below header_row are checked."""

    file_id: str
    tab: str
    header_row: int
    name_col: str
    due_col: str
    done_col: str
    label: str


@dataclass
class EventLink:
    """Which event a reminder is about, when to remind, and what is known and was said so far.

    The series ID, start and zone, and for one event also its ID and original start, stay as they
    were when the link was made, to compare a series that moved with them. With `every`, `event_id`,
    `original_start` (then a key of `announced`) and the fields from `title` to `remind_at` are
    about the next occurrence that wasn't announced yet, or the last one if all were.

    A snoozed copy of one with `every` is for one event, but has a key as `original_start`. Its
    `announced` is empty until it waits for its original to say that the event moved or is gone.
    """

    calendar_id: str
    event_id: str
    series_id: str = ""
    every: bool = False
    original_start: str = ""
    series_start: str = ""
    minutes_before: int | None = None  # this one, or both of the next two
    days_before: int | None = None
    at: time | None = None  # the owner's local time
    title: str = ""
    place: str = ""
    starts_at: datetime | None = None
    all_day: bool = False
    remind_at: datetime | None = None  # shown in lists; the schedule's next_at is the next look
    # The start that was last announced, by occurrence. The keys are for event_reminders.py.
    announced: dict[str, datetime] = field(default_factory=dict)
    paused: bool = False  # the calendar can't be opened, and the owner was told
    snooze_of: str = ""  # for a snoozed copy: the ID of the schedule it was sent for
    looked_at: datetime | None = None  # when the events were last read
    series_zone: str = ""  # of the series when the link was made
    # Series split off this one, by ID, with the key of the first occurrence of each.
    split_off: dict[str, str] = field(default_factory=dict)


@dataclass
class Schedule:
    id: str
    title: str
    kind: Literal["reminder", "sheet_check", "event_reminder"]
    next_at: datetime
    repeat: Repeat | None = None
    text: str = ""
    check: SheetCheck | None = None
    lease_until: datetime | None = None
    event: EventLink | None = None  # for an event_reminder, which has no repeat, text or check


@dataclass
class NoticeRow:
    """A due row, and what Done writes to it. done_value is the value when the notice was sent."""

    file_id: str
    tab: str
    name: str
    name_cell: str
    done_cell: str
    done_value: str


@dataclass
class Notice:
    """A sent reminder or sheet check, kept for its buttons."""

    id: str
    schedule_id: str
    rows: list[NoticeRow]
    expires_at: datetime
    used: bool = False
    claimed_at: datetime | None = None
    failed_taps: list[str] = field(default_factory=list)  # as for PendingEvent
