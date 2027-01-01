"""The store used in production. Only single-field queries, so no extra indexes are needed."""

import json
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from google.api_core.exceptions import NotFound
from google.cloud.firestore import (
    ArrayUnion,
    AsyncClient,
    AsyncDocumentReference,
    AsyncQuery,
    AsyncTransaction,
    Query,
    async_transactional,
)
from google.cloud.firestore_v1.base_query import FieldFilter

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
from assistant.store import (
    CLAIMED_IN,
    MAX_NOTE,
    Claimed,
    Decision,
    Doc,
    add_to_note,
    can_undo,
    claim_update,
    finish_update,
    from_doc,
    is_current,
    is_unfinished,
    lease_reply_update,
    lease_update,
    move_update,
    new_conversation,
    new_run,
    pick_active,
    pick_stuck,
    rows_update,
    schedule_update,
    sorted_edits,
    sorted_replies,
    sorted_schedules,
    to_doc,
)


class FirestoreStore:
    def __init__(self, db: AsyncClient) -> None:
        self._db = db
        self._runs = db.collection("runs")
        self._edits = db.collection("edits")
        self._conversations = db.collection("conversations")
        self._facts = db.collection("facts")
        self._schedules = db.collection("schedules")
        self._replies = db.collection("replies")
        self._current = db.document("state/conversation")
        self._note = db.document("state/note")

    async def _save(self, collection: str, record: Any) -> None:
        await self._db.collection(collection).document(record.id).set(to_doc(record))

    async def _get[T](self, collection: str, cls: type[T], id: str) -> T | None:
        doc = await _read(self._db.collection(collection).document(id))
        return from_doc(cls, doc) if doc else None

    async def _update(
        self, ref: AsyncDocumentReference, change: Callable[[Doc | None], Doc | None]
    ) -> Doc | None:
        """Apply the change worked out from the document, and return the result.

        None if there is no change to make.
        """

        @async_transactional
        async def apply(tx: AsyncTransaction) -> Doc | None:
            doc = await _read(ref, tx)
            update = change(doc)
            if update is None:
                return None
            tx.update(ref, update)
            return doc | update

        return await apply(self._db.transaction())

    async def _claim[T](
        self,
        cls: type[T],
        id: str,
        field: str,
        free: Any,
        taken: Any,
        now: datetime,
        finished: bool = False,
        copies: Sequence[Schedule] = (),
        tap: str = "",
        read: list[NoticeRow] | None = None,
    ) -> T | None:
        ref = self._db.collection(CLAIMED_IN[cls]).document(id)

        @async_transactional
        async def claim(tx: AsyncTransaction) -> T | None:
            doc = await _read(ref, tx)
            update = claim_update(doc, field, free, taken, now, finished, tap, read)
            if update is None:
                return None
            tx.update(ref, update)
            for copy in copies:
                tx.set(self._schedules.document(copy.id), to_doc(copy))
            return from_doc(cls, doc | update)

        return await claim(self._db.transaction())

    async def claim_run(self, run_id: str, trigger: str, now: datetime, request: str = "") -> bool:
        ref = self._runs.document(run_id)

        @async_transactional
        async def claim(tx: AsyncTransaction) -> bool:
            if await _read(ref, tx) is not None:
                return False
            tx.create(ref, to_doc(new_run(run_id, trigger, now, request)))
            return True

        return await claim(self._db.transaction())

    async def set_step(self, run_id: str, step: str) -> None:
        await self._runs.document(run_id).update({"step": step})

    async def record_action(self, run_id: str, text: str) -> None:
        with suppress(NotFound):
            await self._runs.document(run_id).update({"actions": _append(text), "unsure": ""})

    async def set_unsure(self, run_id: str, text: str) -> None:
        with suppress(NotFound):
            await self._runs.document(run_id).update({"unsure": text})

    async def request_stop(self, run_id: str) -> None:
        with suppress(NotFound):
            await self._runs.document(run_id).update({"stop_requested": True})

    async def get_run(self, run_id: str) -> Run | None:
        doc = await _read(self._runs.document(run_id))
        return _to_run(doc) if doc else None

    async def finish_run(self, run_id: str, status: RunStatus) -> None:
        await self._runs.document(run_id).update({"status": status})

    async def _running(self) -> list[Run]:
        query = self._runs.where(filter=FieldFilter("status", "==", "running"))
        return [_to_run(s.to_dict()) for s in await query.get()]

    async def active_run(self, now: datetime) -> Run | None:
        return pick_active(await self._running(), now)

    async def stuck_runs(self, now: datetime, older_than: int) -> list[Run]:
        return pick_stuck(await self._running(), now, older_than)

    async def take_daily_slot(self, day: date, limit: int) -> bool:
        ref = self._db.collection("daily_runs").document(day.isoformat())

        @async_transactional
        async def take(tx: AsyncTransaction) -> bool:
            doc = await _read(ref, tx)
            used = doc["used"] if doc else 0
            if used >= limit:
                return False
            tx.set(ref, {"used": used + 1})
            return True

        return await take(self._db.transaction())

    async def save_reply(self, reply: Reply) -> None:
        await self._save("replies", reply)

    async def lease_replies(self, now: datetime, seconds: int) -> list[Reply]:
        due = self._replies.where(filter=FieldFilter("due_at", "<=", now))
        leased = await self._lease(due, lambda doc: lease_reply_update(doc, now, seconds))
        return sorted_replies(leased)

    async def remove_reply(self, id: str) -> None:
        await self._replies.document(id).delete()

    async def current_conversation(
        self, prompt_version: str, now: datetime, idle_hours: int
    ) -> Conversation:
        @async_transactional
        async def find_or_start(tx: AsyncTransaction) -> tuple[Doc, bool]:
            pointer = await _read(self._current, tx)
            doc = await _read(self._conversations.document(pointer["id"]), tx) if pointer else None
            if is_current(doc, prompt_version, now, idle_hours):
                return doc, False
            doc = to_doc(new_conversation(prompt_version, now))
            del doc["messages"]  # kept in their own collection
            doc["message_count"] = 0
            tx.set(self._conversations.document(doc["id"]), doc)
            tx.set(self._current, {"id": doc["id"]})
            return doc, True

        doc, is_new = await find_or_start(self._db.transaction())
        messages = [] if is_new else await self._load_messages(doc["id"])
        return from_doc(Conversation, doc | {"messages": messages})

    async def _load_messages(self, conversation_id: str) -> list[dict]:
        messages = self._conversations.document(conversation_id).collection("messages")
        return [json.loads(s.get("json")) for s in await messages.order_by("index").get()]

    async def append_messages(
        self, conversation_id: str, messages: list[dict], now: datetime
    ) -> None:
        ref = self._conversations.document(conversation_id)
        # JSON text keeps each message exactly as sent, including key order and nested lists.
        encoded = [json.dumps(m) for m in messages]

        @async_transactional
        async def append(tx: AsyncTransaction) -> None:
            doc = await _read(ref, tx)
            if doc is None:
                raise KeyError(conversation_id)
            start = doc["message_count"]
            for index, text in enumerate(encoded, start):
                message = ref.collection("messages").document(f"{index:06d}")
                tx.set(message, {"index": index, "json": text})
            tx.update(ref, {"last_used_at": now, "message_count": start + len(encoded)})

        await append(self._db.transaction())

    async def end_conversation(self) -> None:
        await self._current.delete()

    async def save_edit(self, edit: EditRecord) -> None:
        await self._save("edits", edit)

    async def edits_for_run(self, run_id: str) -> list[EditRecord]:
        query = self._edits.where(filter=FieldFilter("run_id", "==", run_id))
        return sorted_edits([s.to_dict() for s in await query.get()])

    async def latest_group(self) -> list[EditRecord]:
        newest_first = self._edits.order_by("at", direction=Query.DESCENDING)
        async for snapshot in newest_first.stream():
            if snapshot.get("status") == "applied":
                query = self._group(snapshot.get("group_id"))
                docs = [s.to_dict() for s in await query.get()]
                return sorted_edits([d for d in docs if d["status"] == "applied"])
        return []

    async def newest_group(self) -> list[EditRecord]:
        newest_first = self._edits.order_by("at", direction=Query.DESCENDING)
        async for snapshot in newest_first.stream():
            if can_undo(snapshot.to_dict()):
                docs = [s.to_dict() for s in await self._group(snapshot.get("group_id")).get()]
                return sorted_edits([d for d in docs if can_undo(d)])
        return []

    def _group(self, group_id: str):
        return self._edits.where(filter=FieldFilter("group_id", "==", group_id))

    async def claim_undo(self, group_id: str, undo: Sequence[EditRecord]) -> bool:
        @async_transactional
        async def claim(tx: AsyncTransaction) -> bool:
            snapshots = await self._group(group_id).get(transaction=tx)
            applied = [s for s in snapshots if s.get("status") == "applied"]
            if not applied:
                return False
            for snapshot in applied:
                tx.update(snapshot.reference, {"status": "undone"})
            for record in undo:
                tx.set(self._edits.document(record.id), to_doc(record))
            return True

        return await claim(self._db.transaction())

    async def save_pending(self, pending: PendingEdit) -> None:
        await self._save("pending_edits", pending)

    async def claim_pending(self, id: str, to: Decision, now: datetime) -> PendingEdit | None:
        return await self._claim(
            PendingEdit, id, "status", "waiting", to, now, finished=to == "cancelled"
        )

    async def save_file_request(self, request: PendingFile) -> None:
        await self._save("pending_files", request)

    async def claim_file_request(
        self, id: str, to: Decision, now: datetime, tap: str = ""
    ) -> PendingFile | None:
        finished = to == "cancelled"
        return await self._claim(PendingFile, id, "status", "waiting", to, now, finished, tap=tap)

    async def get_file_request(self, id: str) -> PendingFile | None:
        return await self._get("pending_files", PendingFile, id)

    async def save_event_request(self, request: PendingEvent) -> None:
        await self._save("pending_events", request)

    async def claim_event_request(
        self, id: str, to: Decision, now: datetime, tap: str = ""
    ) -> PendingEvent | None:
        finished = to == "cancelled"
        return await self._claim(PendingEvent, id, "status", "waiting", to, now, finished, tap=tap)

    async def get_event_request(self, id: str) -> PendingEvent | None:
        return await self._get("pending_events", PendingEvent, id)

    async def save_prompt(self, prompt: Prompt) -> None:
        await self._save("prompts", prompt)

    async def get_prompt(self, id: str) -> Prompt | None:
        return await self._get("prompts", Prompt, id)

    async def save_notice(self, notice: Notice) -> None:
        await self._save("notices", notice)

    async def get_notice(self, id: str) -> Notice | None:
        return await self._get("notices", Notice, id)

    async def open_notices(self, now: datetime) -> list[Notice]:
        # Used ones are left out here, because a query for both would need an index of its own.
        query = self._db.collection("notices").where(filter=FieldFilter("expires_at", ">", now))
        docs = [s.to_dict() for s in await query.get()]
        return [from_doc(Notice, d) for d in docs if not d["used"]]

    async def replace_rows(self, read: Notice, rows: list[NoticeRow]) -> bool:
        ref = self._db.collection("notices").document(read.id)
        return await self._update(ref, lambda doc: rows_update(doc, read, rows)) is not None

    async def claim_notice(
        self,
        id: str,
        now: datetime,
        copies: Sequence[Schedule] = (),
        read: list[NoticeRow] | None = None,
        tap: str = "",
    ) -> Notice | None:
        finished = bool(copies)
        return await self._claim(
            Notice, id, "used", False, True, now, finished, copies, tap=tap, read=read
        )

    async def finish_claim(self, claimed: Claimed) -> bool:
        ref = self._db.collection(CLAIMED_IN[type(claimed)]).document(claimed.id)
        return await self._update(ref, lambda doc: finish_update(doc, claimed)) is not None

    async def unfinished_claims(self, now: datetime, older_than: int) -> list[Claimed]:
        before = now - timedelta(seconds=older_than)
        found = []
        for cls, collection in CLAIMED_IN.items():
            # A missing or empty claim time never matches a comparison with a time.
            query = self._db.collection(collection).where(
                filter=FieldFilter("claimed_at", "<=", before)
            )
            docs = [s.to_dict() for s in await query.get()]
            found += [from_doc(cls, d) for d in docs if is_unfinished(d, before)]
        return found

    async def facts(self) -> dict[str, str]:
        docs = [s.to_dict() for s in await self._facts.get()]
        return dict(sorted((d["key"], d["value"]) for d in docs))

    def _fact(self, key: str) -> AsyncDocumentReference:
        # Hashed because document IDs can't hold every key, for example one with a slash.
        return self._facts.document(sha256(key.encode()).hexdigest())

    async def set_fact(self, key: str, value: str) -> None:
        await self._fact(key).set({"key": key, "value": value})

    async def delete_fact(self, key: str) -> None:
        await self._fact(key).delete()

    async def save_schedule(self, schedule: Schedule) -> None:
        await self._save("schedules", schedule)

    async def schedules(self) -> list[Schedule]:
        return sorted_schedules([s.to_dict() for s in await self._schedules.get()])

    async def delete_schedule(self, id: str) -> bool:
        return await self._take(self._schedules.document(id)) is not None

    async def move_schedule(
        self,
        id: str,
        expected_next_at: datetime,
        next_at: datetime | None,
        event: EventLink | None = None,
        read: EventLink | None = None,
        free_at: datetime | None = None,
    ) -> bool:
        ref = self._schedules.document(id)

        @async_transactional
        async def move(tx: AsyncTransaction) -> bool:
            update = move_update(
                await _read(ref, tx), expected_next_at, next_at, event, read, free_at
            )
            if update is None:
                return False
            if next_at is None:
                tx.delete(ref)
            else:
                tx.update(ref, update)
            return True

        return await move(self._db.transaction())

    async def update_schedule(self, id: str, **changes: Any) -> Schedule | None:
        doc = await self._update(
            self._schedules.document(id), lambda doc: doc and schedule_update(doc, changes)
        )
        return from_doc(Schedule, doc) if doc else None

    async def lease_due(self, now: datetime, seconds: int) -> list[Schedule]:
        due = self._schedules.where(filter=FieldFilter("next_at", "<=", now))
        return sorted_schedules(await self._lease(due, lambda doc: lease_update(doc, now, seconds)))

    async def _lease(self, due: AsyncQuery, lease: Callable[[Doc | None], Doc | None]) -> list[Doc]:
        # Skip held ones first, so that a busy schedule doesn't cost a transaction.
        free = [s.reference for s in await due.get() if lease(s.to_dict())]
        leased = [await self._update(ref, lease) for ref in free]
        return [d for d in leased if d]

    async def add_note(self, text: str) -> None:
        await self._note.set({"added": _append(text[-MAX_NOTE:])}, merge=True)

    async def take_note(self) -> str | None:
        doc = await self._take(self._note)
        return add_to_note(None, "\n".join(_texts(doc["added"]))) if doc else None

    async def _take(self, ref: AsyncDocumentReference) -> Doc | None:
        """Delete a document and return what it held."""

        @async_transactional
        async def take(tx: AsyncTransaction) -> Doc | None:
            doc = await _read(ref, tx)
            if doc is not None:
                tx.delete(ref)
            return doc

        return await take(self._db.transaction())


async def _read(ref: AsyncDocumentReference, tx: AsyncTransaction | None = None) -> Doc | None:
    return (await ref.get(transaction=tx)).to_dict()


def _append(text: str) -> ArrayUnion:
    """Add to a list without reading it, so that simultaneous additions never conflict.

    Firestore skips an item the list already has, so the ID keeps repeated texts.
    """
    return ArrayUnion([{"id": uuid4().hex, "text": text}])


def _texts(added: list[Doc]) -> list[str]:
    return [item["text"] for item in added]


def _to_run(doc: Doc) -> Run:
    return from_doc(Run, doc | {"actions": _texts(doc.get("actions", []))})
