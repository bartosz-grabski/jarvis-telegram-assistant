"""Storage interface, the rules both stores share, and an in-memory store for tests."""

import json
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import TypeAdapter

from assistant.models import (
    Conversation,
    EditRecord,
    EventLink,
    Notice,
    NoticeRow,
    PendingEdit,
    PendingEvent,
    PendingFile,
    Prompt,
    Reply,
    Run,
    RunStatus,
    Schedule,
)

# Longer than any run can last, since Cloud Run ends requests after 330 s.
ACTIVE_RUN_SECONDS = 330

MAX_NOTE = 2000  # characters
MAX_REQUEST = 100  # characters

type Doc = dict[str, Any]
type Decision = Literal["approved", "cancelled"]
type Claimed = PendingEdit | PendingFile | PendingEvent | Notice

CLAIMED_IN: dict[type, str] = {
    PendingEdit: "pending_edits",
    PendingFile: "pending_files",
    PendingEvent: "pending_events",
    Notice: "notices",
}


class Store(Protocol):
    """Datetimes come back in UTC, whatever zone they were saved in. Records are copies."""

    async def claim_run(self, run_id: str, trigger: str, now: datetime, request: str = "") -> bool:
        """Start a run. False if it already exists. A long request text is shortened."""

    async def set_step(self, run_id: str, step: str) -> None: ...

    async def record_action(self, run_id: str, text: str) -> None:
        """Add to the run's `actions` and clear `unsure`. Does nothing if the run doesn't exist."""

    async def set_unsure(self, run_id: str, text: str) -> None:
        """Set the run's `unsure`. Does nothing if the run doesn't exist."""

    async def request_stop(self, run_id: str) -> None:
        """Does nothing if the run doesn't exist."""

    async def get_run(self, run_id: str) -> Run | None: ...

    async def finish_run(self, run_id: str, status: RunStatus) -> None: ...

    async def active_run(self, now: datetime) -> Run | None:
        """The running request, ignoring runs too old to be alive."""

    async def stuck_runs(self, now: datetime, older_than: int) -> list[Run]:
        """Runs still marked running `older_than` seconds after they started."""

    async def take_daily_slot(self, day: date, limit: int) -> bool: ...

    async def save_reply(self, reply: Reply) -> None:
        """Keep a reply that wasn't delivered, or replace the one with this ID."""

    async def lease_replies(self, now: datetime, seconds: int) -> list[Reply]:
        """Due replies, oldest first. Each is due again after `seconds`, unless removed."""

    async def remove_reply(self, id: str) -> None: ...

    async def current_conversation(
        self, prompt_version: str, now: datetime, idle_hours: int
    ) -> Conversation:
        """The conversation in use, or a new one if it is idle, ended or has another prompt."""

    async def append_messages(
        self, conversation_id: str, messages: list[dict], now: datetime
    ) -> None: ...

    async def end_conversation(self) -> None: ...

    async def save_edit(self, edit: EditRecord) -> None: ...

    async def edits_for_run(self, run_id: str) -> list[EditRecord]: ...

    async def latest_group(self) -> list[EditRecord]:
        """The applied edits of the latest group that has any."""

    async def newest_group(self) -> list[EditRecord]:
        """The latest group's edits that are applied, unknown or being written.

        Added tabs are ignored. An unsettled undo counts too, with its own records.
        """

    async def claim_undo(self, group_id: str, undo: Sequence[EditRecord]) -> bool:
        """Mark the group's applied edits as undone, and save the records of the undo with it.

        False, with nothing saved, if no edit was applied.
        """

    async def save_pending(self, pending: PendingEdit) -> None: ...

    async def claim_pending(self, id: str, to: Decision, now: datetime) -> PendingEdit | None:
        """None unless waiting and unexpired."""

    async def save_file_request(self, request: PendingFile) -> None: ...

    async def claim_file_request(
        self, id: str, to: Decision, now: datetime, tap: str = ""
    ) -> PendingFile | None:
        """None unless waiting and unexpired. Also None if `tap` is one of its failed ones."""

    async def get_file_request(self, id: str) -> PendingFile | None:
        """Used and expired ones too."""

    async def save_event_request(self, request: PendingEvent) -> None: ...

    async def claim_event_request(
        self, id: str, to: Decision, now: datetime, tap: str = ""
    ) -> PendingEvent | None:
        """None unless waiting and unexpired. Also None if `tap` is one of its failed ones."""

    async def get_event_request(self, id: str) -> PendingEvent | None:
        """Used and expired ones too."""

    async def save_prompt(self, prompt: Prompt) -> None: ...

    async def get_prompt(self, id: str) -> Prompt | None:
        """Used and expired ones too."""

    async def save_notice(self, notice: Notice) -> None: ...

    async def get_notice(self, id: str) -> Notice | None:
        """Used and expired ones too."""

    async def open_notices(self, now: datetime) -> list[Notice]:
        """Those that are neither used nor expired, in no order."""

    async def replace_rows(self, read: Notice, rows: list[NoticeRow]) -> bool:
        """False, with nothing changed, if it was used or no longer has the rows that were read."""

    async def claim_notice(
        self,
        id: str,
        now: datetime,
        copies: Sequence[Schedule] = (),
        read: list[NoticeRow] | None = None,
        tap: str = "",
    ) -> Notice | None:
        """None if used or expired. Snoozed copies are saved with the claim, which finishes it.

        With `read`, also None if it no longer has those rows. Also None if `tap` is one of its
        failed ones.
        """

    async def finish_claim(self, claimed: Claimed) -> bool:
        """Say that a claimed button's work is over. False if that claim was already finished."""

    async def unfinished_claims(self, now: datetime, older_than: int) -> list[Claimed]:
        """Claims not finished `older_than` seconds later. Cancelling leaves nothing to finish."""

    async def facts(self) -> dict[str, str]: ...

    async def set_fact(self, key: str, value: str) -> None: ...

    async def delete_fact(self, key: str) -> None: ...

    async def save_schedule(self, schedule: Schedule) -> None: ...

    async def schedules(self) -> list[Schedule]:
        """All schedules, the next one first."""

    async def delete_schedule(self, id: str) -> bool: ...

    async def move_schedule(
        self,
        id: str,
        expected_next_at: datetime,
        next_at: datetime | None,
        event: EventLink | None = None,
        read: EventLink | None = None,
        free_at: datetime | None = None,
    ) -> bool:
        """Set the next run and end the lease, or delete the schedule if `next_at` is None.

        An `event` replaces the saved link in the same write. Without it, that stays as it is.
        `read` is the link that the caller read before. It is needed with `event`, and to delete
        a schedule that has a link, so that nobody undoes what someone else saved since.
        `free_at` is the present time, for a caller that must leave it alone while a tick holds it.
        False, with nothing changed, if it is gone or held, or no longer has the expected time or
        that link.
        """

    async def update_schedule(self, id: str, **changes: Any) -> Schedule | None:
        """Change only the given fields. A new `next_at` ends the lease. None if it is gone."""

    async def lease_due(self, now: datetime, seconds: int) -> list[Schedule]:
        """Due schedules that nobody else holds. Each is held until `now + seconds`."""

    async def add_note(self, text: str) -> None:
        """Add to the note for the next message, dropping the oldest part if it gets long."""

    async def take_note(self) -> str | None:
        """Remove the note and return it."""


# Shared rules


def to_doc(record: Any) -> Doc:
    """Turn a record into plain values that Firestore accepts."""
    return _plain(asdict(record))


def from_doc[T](cls: type[T], doc: Doc) -> T:
    return _adapter(cls).validate_python(doc)


def _plain(value: Any) -> Any:
    match value:
        case dict():
            return {k: _plain(v) for k, v in value.items()}
        case list():
            return [_plain(v) for v in value]
        case datetime():
            if value.tzinfo is None:
                raise ValueError("Datetimes must be timezone-aware")
            return value.astimezone(UTC)
        case time():
            return value.isoformat()
    return value


@lru_cache
def _adapter(cls: type) -> TypeAdapter:
    return TypeAdapter(cls)


def new_run(run_id: str, trigger: str, now: datetime, request: str) -> Run:
    if len(request) > MAX_REQUEST:
        request = request[:MAX_REQUEST] + "..."
    return Run(run_id, trigger, "running", now, request=request)


def new_conversation(prompt_version: str, now: datetime) -> Conversation:
    return Conversation(uuid4().hex, prompt_version, now)


def is_current(doc: Doc | None, prompt_version: str, now: datetime, idle_hours: int) -> bool:
    return (
        doc is not None
        and doc["prompt_version"] == prompt_version
        and now - doc["last_used_at"] < timedelta(hours=idle_hours)
    )


def claim_update(
    doc: Doc | None,
    field: str,
    free: Any,
    taken: Any,
    now: datetime,
    finished: bool,
    tap: str = "",
    read: list[NoticeRow] | None = None,
) -> Doc | None:
    """The change that claims a one-time record, or None if it is used or expired.

    Also None if `tap` already failed for this record, or if it doesn't have the rows `read`.
    """
    if doc is None or doc[field] != free or doc["expires_at"] <= now:
        return None
    if tap and tap in doc.get("failed_taps", []):
        return None
    if read is not None and doc["rows"] != _rows(read):
        return None
    return {field: taken, "claimed_at": None if finished else now.astimezone(UTC)}


def rows_update(doc: Doc | None, read: Notice, rows: list[NoticeRow]) -> Doc | None:
    """The change that replaces a notice's rows, or None if it was used or has others by now."""
    if doc is None or doc["used"] or doc["rows"] != _rows(read.rows):
        return None
    return {"rows": _rows(rows)}


def _rows(rows: list[NoticeRow]) -> list[Doc]:
    return [to_doc(row) for row in rows]


def finish_update(doc: Doc | None, claimed: Claimed) -> Doc | None:
    """The change that finishes this claim, or None if it is finished or was made again."""
    if doc is None or claimed.claimed_at is None or doc.get("claimed_at") != claimed.claimed_at:
        return None
    return {"claimed_at": None}


def is_unfinished(doc: Doc, before: datetime) -> bool:
    """A record saved again as unused keeps its old claim time, so that alone isn't enough."""
    taken = doc.get("used") or doc.get("status") == "approved"
    return bool(taken and doc.get("claimed_at") and doc["claimed_at"] <= before)


def move_update(
    doc: Doc | None,
    expected: datetime,
    next_at: datetime | None,
    event: EventLink | None,
    read: EventLink | None,
    free_at: datetime | None = None,
) -> Doc | None:
    """The change that moves a schedule, or None if it is gone, was moved or has another link.

    With `free_at`, also None if someone holds it at that time.
    """
    if doc is None or doc["next_at"] != expected:
        return None
    if free_at and _is_held(doc, free_at):
        return None
    if not read and (event or (next_at is None and doc.get("event"))):
        raise ValueError("A link can only be replaced or deleted by whoever read it")
    # As records, because an older document can lack fields.
    if read and from_doc(Schedule, doc).event != read:
        return None
    link = {"event": to_doc(event)} if event else {}
    return {"next_at": next_at and next_at.astimezone(UTC), "lease_until": None} | link


def schedule_update(doc: Doc, changes: Doc) -> Doc:
    if "next_at" in changes:
        changes = {"lease_until": None} | changes
    changed = to_doc(replace(from_doc(Schedule, doc), **changes))
    return {field: changed[field] for field in changes}


def lease_update(doc: Doc | None, now: datetime, seconds: int) -> Doc | None:
    """The change that leases a schedule, or None if it isn't due or is already held."""
    if doc is None or doc["next_at"] > now:
        return None
    if _is_held(doc, now):
        return None
    return {"lease_until": (now + timedelta(seconds=seconds)).astimezone(UTC)}


def _is_held(doc: Doc, now: datetime) -> bool:
    return bool(doc["lease_until"]) and doc["lease_until"] > now


def lease_reply_update(doc: Doc | None, now: datetime, seconds: int) -> Doc | None:
    """The change that puts a reply off while it is being sent, or None if it isn't due."""
    if doc is None or doc["due_at"] > now:
        return None
    return {"due_at": (now + timedelta(seconds=seconds)).astimezone(UTC)}


def add_to_note(earlier: str | None, text: str) -> str:
    return "\n".join(filter(None, [earlier, text]))[-MAX_NOTE:]


def can_undo(doc: Doc) -> bool:
    """An applied or unsettled edit of a cell. An added tab has no cell."""
    return bool(doc["cell"]) and doc["status"] in ("applied", "unknown", "writing")


def pick_active(runs: list[Run], now: datetime) -> Run | None:
    alive = [r for r in runs if now - r.started_at < timedelta(seconds=ACTIVE_RUN_SECONDS)]
    return min(alive, key=lambda r: r.started_at, default=None)


def pick_stuck(runs: list[Run], now: datetime, older_than: int) -> list[Run]:
    return [r for r in runs if now - r.started_at >= timedelta(seconds=older_than)]


def sorted_edits(docs: list[Doc]) -> list[EditRecord]:
    return sorted((from_doc(EditRecord, d) for d in docs), key=lambda e: (e.at, e.id))


def sorted_schedules(docs: list[Doc]) -> list[Schedule]:
    return sorted((from_doc(Schedule, d) for d in docs), key=lambda s: (s.next_at, s.id))


def sorted_replies(docs: list[Doc]) -> list[Reply]:
    return sorted((from_doc(Reply, d) for d in docs), key=lambda r: (r.at, r.id))


class MemoryStore:
    """Holds the same documents as Firestore. No method awaits, so each one is atomic."""

    def __init__(self) -> None:
        self._docs: dict[str, dict[str, Doc]] = defaultdict(dict)
        self._messages: dict[str, list[str]] = {}
        self._facts: dict[str, str] = {}
        self._slots: dict[date, int] = {}
        self._current: str | None = None
        self._note: str | None = None

    def _save(self, kind: str, record: Any) -> None:
        self._docs[kind][record.id] = to_doc(record)

    def _get[T](self, kind: str, cls: type[T], id: str) -> T | None:
        doc = self._docs[kind].get(id)
        return from_doc(cls, doc) if doc else None

    def _claim[T](
        self,
        cls: type[T],
        id: str,
        field: str,
        free: Any,
        taken: Any,
        now: datetime,
        finished: bool = False,
        tap: str = "",
        read: list[NoticeRow] | None = None,
    ) -> T | None:
        doc = self._docs[CLAIMED_IN[cls]].get(id)
        update = claim_update(doc, field, free, taken, now, finished, tap, read)
        if update is None:
            return None
        doc.update(update)
        return from_doc(cls, doc)

    def _lease(self, kind: str, lease: Callable[[Doc], Doc | None]) -> list[Doc]:
        leased = []
        for doc in self._docs[kind].values():
            if update := lease(doc):
                doc.update(update)
                leased.append(doc)
        return leased

    async def claim_run(self, run_id: str, trigger: str, now: datetime, request: str = "") -> bool:
        if run_id in self._docs["runs"]:
            return False
        self._save("runs", new_run(run_id, trigger, now, request))
        return True

    async def set_step(self, run_id: str, step: str) -> None:
        self._docs["runs"][run_id]["step"] = step

    async def record_action(self, run_id: str, text: str) -> None:
        if run_id in self._docs["runs"]:
            self._docs["runs"][run_id]["actions"].append(text)
            self._docs["runs"][run_id]["unsure"] = ""

    async def set_unsure(self, run_id: str, text: str) -> None:
        if run_id in self._docs["runs"]:
            self._docs["runs"][run_id]["unsure"] = text

    async def request_stop(self, run_id: str) -> None:
        if run_id in self._docs["runs"]:
            self._docs["runs"][run_id]["stop_requested"] = True

    async def get_run(self, run_id: str) -> Run | None:
        return self._get("runs", Run, run_id)

    async def finish_run(self, run_id: str, status: RunStatus) -> None:
        self._docs["runs"][run_id]["status"] = status

    def _running(self) -> list[Run]:
        docs = self._docs["runs"].values()
        return [from_doc(Run, d) for d in docs if d["status"] == "running"]

    async def active_run(self, now: datetime) -> Run | None:
        return pick_active(self._running(), now)

    async def stuck_runs(self, now: datetime, older_than: int) -> list[Run]:
        return pick_stuck(self._running(), now, older_than)

    async def take_daily_slot(self, day: date, limit: int) -> bool:
        used = self._slots.get(day, 0)
        if used >= limit:
            return False
        self._slots[day] = used + 1
        return True

    async def save_reply(self, reply: Reply) -> None:
        self._save("replies", reply)

    async def lease_replies(self, now: datetime, seconds: int) -> list[Reply]:
        return sorted_replies(
            self._lease("replies", lambda doc: lease_reply_update(doc, now, seconds))
        )

    async def remove_reply(self, id: str) -> None:
        self._docs["replies"].pop(id, None)

    async def current_conversation(
        self, prompt_version: str, now: datetime, idle_hours: int
    ) -> Conversation:
        doc = self._docs["conversations"].get(self._current) if self._current else None
        if not is_current(doc, prompt_version, now, idle_hours):
            conversation = new_conversation(prompt_version, now)
            self._save("conversations", conversation)
            self._messages[conversation.id] = []
            self._current = conversation.id
            return conversation
        messages = [json.loads(m) for m in self._messages[doc["id"]]]
        return from_doc(Conversation, doc | {"messages": messages})

    async def append_messages(
        self, conversation_id: str, messages: list[dict], now: datetime
    ) -> None:
        self._docs["conversations"][conversation_id]["last_used_at"] = now.astimezone(UTC)
        self._messages[conversation_id] += [json.dumps(m) for m in messages]

    async def end_conversation(self) -> None:
        self._current = None

    async def save_edit(self, edit: EditRecord) -> None:
        self._save("edits", edit)

    async def edits_for_run(self, run_id: str) -> list[EditRecord]:
        return sorted_edits([d for d in self._docs["edits"].values() if d["run_id"] == run_id])

    def _applied(self) -> list[Doc]:
        return [d for d in self._docs["edits"].values() if d["status"] == "applied"]

    async def latest_group(self) -> list[EditRecord]:
        edits = sorted_edits(self._applied())
        return [e for e in edits if e.group_id == edits[-1].group_id]

    async def newest_group(self) -> list[EditRecord]:
        edits = sorted_edits([d for d in self._docs["edits"].values() if can_undo(d)])
        return [e for e in edits if e.group_id == edits[-1].group_id]

    async def claim_undo(self, group_id: str, undo: Sequence[EditRecord]) -> bool:
        docs = [d for d in self._applied() if d["group_id"] == group_id]
        if not docs:
            return False
        for doc in docs:
            doc["status"] = "undone"
        for record in undo:
            self._save("edits", record)
        return True

    async def save_pending(self, pending: PendingEdit) -> None:
        self._save("pending_edits", pending)

    async def claim_pending(self, id: str, to: Decision, now: datetime) -> PendingEdit | None:
        return self._claim(
            PendingEdit, id, "status", "waiting", to, now, finished=to == "cancelled"
        )

    async def save_file_request(self, request: PendingFile) -> None:
        self._save("pending_files", request)

    async def claim_file_request(
        self, id: str, to: Decision, now: datetime, tap: str = ""
    ) -> PendingFile | None:
        finished = to == "cancelled"
        return self._claim(PendingFile, id, "status", "waiting", to, now, finished, tap)

    async def get_file_request(self, id: str) -> PendingFile | None:
        return self._get("pending_files", PendingFile, id)

    async def save_event_request(self, request: PendingEvent) -> None:
        self._save("pending_events", request)

    async def claim_event_request(
        self, id: str, to: Decision, now: datetime, tap: str = ""
    ) -> PendingEvent | None:
        finished = to == "cancelled"
        return self._claim(PendingEvent, id, "status", "waiting", to, now, finished, tap)

    async def get_event_request(self, id: str) -> PendingEvent | None:
        return self._get("pending_events", PendingEvent, id)

    async def save_prompt(self, prompt: Prompt) -> None:
        self._save("prompts", prompt)

    async def get_prompt(self, id: str) -> Prompt | None:
        return self._get("prompts", Prompt, id)

    async def save_notice(self, notice: Notice) -> None:
        self._save("notices", notice)

    async def get_notice(self, id: str) -> Notice | None:
        return self._get("notices", Notice, id)

    async def open_notices(self, now: datetime) -> list[Notice]:
        docs = self._docs["notices"].values()
        return [from_doc(Notice, d) for d in docs if d["expires_at"] > now and not d["used"]]

    async def replace_rows(self, read: Notice, rows: list[NoticeRow]) -> bool:
        doc = self._docs["notices"].get(read.id)
        update = rows_update(doc, read, rows)
        if update is None:
            return False
        doc.update(update)
        return True

    async def claim_notice(
        self,
        id: str,
        now: datetime,
        copies: Sequence[Schedule] = (),
        read: list[NoticeRow] | None = None,
        tap: str = "",
    ) -> Notice | None:
        finished = bool(copies)
        notice = self._claim(Notice, id, "used", False, True, now, finished, tap, read)
        if notice:
            for copy in copies:
                self._save("schedules", copy)
        return notice

    async def finish_claim(self, claimed: Claimed) -> bool:
        doc = self._docs[CLAIMED_IN[type(claimed)]].get(claimed.id)
        update = finish_update(doc, claimed)
        if update is None:
            return False
        doc.update(update)
        return True

    async def unfinished_claims(self, now: datetime, older_than: int) -> list[Claimed]:
        before = now - timedelta(seconds=older_than)
        return [
            from_doc(cls, doc)
            for cls, kind in CLAIMED_IN.items()
            for doc in self._docs[kind].values()
            if is_unfinished(doc, before)
        ]

    async def facts(self) -> dict[str, str]:
        return dict(sorted(self._facts.items()))

    async def set_fact(self, key: str, value: str) -> None:
        self._facts[key] = value

    async def delete_fact(self, key: str) -> None:
        self._facts.pop(key, None)

    async def save_schedule(self, schedule: Schedule) -> None:
        self._save("schedules", schedule)

    async def schedules(self) -> list[Schedule]:
        return sorted_schedules(list(self._docs["schedules"].values()))

    async def delete_schedule(self, id: str) -> bool:
        return self._docs["schedules"].pop(id, None) is not None

    async def move_schedule(
        self,
        id: str,
        expected_next_at: datetime,
        next_at: datetime | None,
        event: EventLink | None = None,
        read: EventLink | None = None,
        free_at: datetime | None = None,
    ) -> bool:
        doc = self._docs["schedules"].get(id)
        update = move_update(doc, expected_next_at, next_at, event, read, free_at)
        if update is None:
            return False
        if next_at is None:
            del self._docs["schedules"][id]
        else:
            doc.update(update)
        return True

    async def update_schedule(self, id: str, **changes: Any) -> Schedule | None:
        doc = self._docs["schedules"].get(id)
        if doc is None:
            return None
        doc.update(schedule_update(doc, changes))
        return from_doc(Schedule, doc)

    async def lease_due(self, now: datetime, seconds: int) -> list[Schedule]:
        return sorted_schedules(
            self._lease("schedules", lambda doc: lease_update(doc, now, seconds))
        )

    async def add_note(self, text: str) -> None:
        self._note = add_to_note(self._note, text)

    async def take_note(self) -> str | None:
        note, self._note = self._note, None
        return note
