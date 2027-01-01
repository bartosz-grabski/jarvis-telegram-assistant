import asyncio
import os
import random
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from uuid import uuid4

import pytest
from google.api_core.exceptions import Aborted

from assistant.models import (
    CellChange,
    EditRecord,
    EventLink,
    Notice,
    NoticeRow,
    PendingEdit,
    PendingEvent,
    PendingFile,
    Prompt,
    Repeat,
    Reply,
    RowLabel,
    Run,
    Schedule,
    SheetCheck,
)
from assistant.store import MemoryStore, Store, from_doc, to_doc
from tests.fakes import WARSAW

NOW = datetime(2026, 12, 25, 9, 0, 0, 123456, tzinfo=UTC)
LATER = NOW + timedelta(hours=24)


@pytest.fixture(params=["memory", "firestore"])
async def store(request) -> Store:
    if request.param == "memory":
        return MemoryStore()
    if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
        pytest.skip("needs the Firestore emulator")
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore

    from assistant.store_firestore import FirestoreStore

    # A new project ID per test gives each test an empty database.
    project = f"demo-{uuid4().hex[:12]}"
    return FirestoreStore(firestore.AsyncClient(project, credentials=AnonymousCredentials()))


def edit(id: str, group: str = "g1", at: datetime = NOW, **fields) -> EditRecord:
    values = {
        "run_id": "r1",
        "file_id": "f1",
        "file_name": "Rośliny",
        "tab": "Sheet1",
        "cell": "D5",
        "old_raw": "46356",
        "new_input": "2026-12-25",
        "new_raw": "46381",
        "status": "applied",
    } | fields
    return EditRecord(id=id, group_id=group, at=at, **values)


def pending(id: str, expires_at: datetime = LATER) -> PendingEdit:
    changes = [CellChange("E5", "2026-12-30", "2027-01-05"), CellChange("E6", "", "x")]
    formulas = {"E5": "=D5+I5"}
    return PendingEdit(
        id, "f1", "Rośliny", "Sheet1", changes, expires_at, "waiting", formulas=formulas
    )


def event_request(id: str, expires_at: datetime = LATER) -> PendingEvent:
    # None clears a field at Google, so it must come back as None.
    body = {"summary": "Przegląd", "start": {"dateTime": "2027-01-04T14:00:00", "date": None}}
    return PendingEvent(
        id, "change", "following", "c1", "e1", "v1", "Review", body, True, expires_at,
        series_id="s1", split="2027-01-18T14:00:00+01:00", risks="m1", by_plan=True,
    )  # fmt: skip


def schedule(id: str, next_at: datetime = NOW, **fields) -> Schedule:
    values = {"kind": "reminder", "repeat": None, "text": "call", "check": None} | fields
    return Schedule(id=id, title=f"title {id}", next_at=next_at, lease_until=None, **values)


async def settled(call):
    """The result of a transaction that runs at the same time as another.

    The emulator can abort all of them at once, and the client tries again without a pause, so they
    can collide until it runs out of attempts. Nothing was saved then, so it is made again. The
    random pause, longer each time, lets one of them finish before the others start.
    """
    for longest in (2, 4, 6):
        try:
            return await call()
        except ValueError as error:
            if not isinstance(error.__cause__, Aborted):
                raise
        await asyncio.sleep(random.uniform(0, longest))
    return await call()


async def claim_at_once(claim) -> list:
    """Run the same claim three times together and return the ones that succeeded."""
    return [r for r in await asyncio.gather(*(settled(claim) for _ in range(3))) if r]


# Runs


async def test_run_claimed_once(store):
    assert await store.claim_run("r1", "chat", NOW)
    assert not await store.claim_run("r1", "chat", NOW)


async def test_simultaneous_run_claims_have_one_winner(store):
    assert len(await claim_at_once(lambda: store.claim_run("r1", "chat", NOW))) == 1


async def test_run_progress(store):
    assert await store.get_run("r1") is None
    await store.claim_run("r1", "chat", NOW)
    await store.set_step("r1", "read_sheet")
    await store.request_stop("r1")
    run = await store.get_run("r1")
    assert (run.id, run.trigger, run.status, run.started_at) == ("r1", "chat", "running", NOW)
    assert (run.step, run.stop_requested) == ("read_sheet", True)
    await store.finish_run("r1", "stopped")
    assert (await store.get_run("r1")).status == "stopped"


async def test_stop_for_unknown_run_does_nothing(store):
    await store.request_stop("gone")
    assert await store.get_run("gone") is None


async def test_active_run(store):
    assert await store.active_run(NOW) is None
    await store.claim_run("r1", "chat", NOW)
    assert (await store.active_run(NOW + timedelta(seconds=100))).id == "r1"
    await store.finish_run("r1", "done")
    assert await store.active_run(NOW) is None


async def test_dead_run_is_not_active(store):
    await store.claim_run("r1", "chat", NOW)
    assert await store.active_run(NOW + timedelta(minutes=10)) is None


async def test_stuck_runs(store):
    await store.claim_run("old", "chat", NOW - timedelta(seconds=240))
    await store.claim_run("new", "chat", NOW - timedelta(seconds=239))
    await store.claim_run("finished", "chat", NOW - timedelta(seconds=900))
    await store.finish_run("finished", "failed")
    assert [r.id for r in await store.stuck_runs(NOW, 240)] == ["old"]


async def test_daily_slots_stop_at_limit(store):
    day = date(2026, 12, 25)
    assert [await store.take_daily_slot(day, 2) for _ in range(3)] == [True, True, False]
    assert await store.take_daily_slot(day + timedelta(days=1), 2)


async def test_simultaneous_daily_slots_stay_within_limit(store):
    day = date(2026, 12, 25)
    assert len(await claim_at_once(lambda: store.take_daily_slot(day, 2))) == 2


async def test_run_keeps_a_short_request(store):
    await store.claim_run("r1", "chat", NOW, "Podlałem monsterę")
    await store.claim_run("r2", "chat", NOW, "x" * 500)
    await store.claim_run("r3", "chat", NOW)
    assert (await store.get_run("r1")).request == "Podlałem monsterę"
    assert (await store.get_run("r2")).request == "x" * 100 + "..."
    assert (await store.get_run("r3")).request == ""


async def test_run_keeps_its_completed_actions(store):
    await store.claim_run("r1", "chat", NOW)
    assert (await store.get_run("r1")).actions == []
    # The same text twice means it happened twice.
    for text in ("Saved the reminder Pills", "Remembered plants", "Saved the reminder Pills"):
        await store.record_action("r1", text)
    await store.set_step("r1", "write answer")
    expected = ["Saved the reminder Pills", "Remembered plants", "Saved the reminder Pills"]
    assert (await store.get_run("r1")).actions == expected
    [stuck] = await store.stuck_runs(NOW + timedelta(seconds=240), 240)
    assert stuck.actions == expected
    await store.record_action("gone", "x")
    assert await store.get_run("gone") is None


async def test_run_keeps_what_it_was_writing_until_that_is_recorded(store):
    await store.claim_run("r1", "chat", NOW)
    assert (await store.get_run("r1")).unsure == ""
    await store.set_unsure("r1", "The event may have been saved.")
    [stuck] = await store.stuck_runs(NOW + timedelta(seconds=240), 240)
    assert stuck.unsure == "The event may have been saved."
    await store.record_action("r1", "Created the event")
    run = await store.get_run("r1")
    assert (run.unsure, run.actions) == ("", ["Created the event"])
    await store.set_unsure("r1", "x")
    await store.set_unsure("r1", "")
    assert (await store.get_run("r1")).unsure == ""
    await store.set_unsure("gone", "x")
    assert await store.get_run("gone") is None


async def test_simultaneous_actions_are_all_kept(store):
    await store.claim_run("r1", "chat", NOW)
    await asyncio.gather(*(store.record_action("r1", text) for text in "abcdefgh"))
    assert sorted((await store.get_run("r1")).actions) == list("abcdefgh")


# Undelivered replies


async def test_undelivered_reply_is_leased_until_removed(store):
    await store.save_reply(Reply("r2", "later", NOW, NOW + timedelta(minutes=5)))
    await store.save_reply(Reply("r1", "Zapisane 🌱", NOW - timedelta(minutes=1), NOW))
    held = NOW + timedelta(seconds=60)
    assert await store.lease_replies(NOW - timedelta(seconds=1), 60) == []
    assert await store.lease_replies(NOW, 60) == [
        Reply("r1", "Zapisane 🌱", NOW - timedelta(minutes=1), held)
    ]
    assert await store.lease_replies(held - timedelta(seconds=1), 60) == []
    assert [r.id for r in await store.lease_replies(held, 60)] == ["r1"]
    await store.remove_reply("r1")
    await store.remove_reply("r1")
    assert [r.id for r in await store.lease_replies(NOW + timedelta(hours=1), 60)] == ["r2"]


async def test_simultaneous_ticks_lease_a_reply_once(store):
    await store.save_reply(Reply("r1", "Saved", NOW, NOW))
    assert len(await claim_at_once(lambda: store.lease_replies(NOW, 60))) == 1


# Conversations


async def test_new_conversation_after_idle_or_prompt_change(store):
    a = await store.current_conversation("v1", NOW, 4)
    await store.append_messages(a.id, [{"role": "user", "content": "hi"}], NOW)
    assert (await store.current_conversation("v1", NOW + timedelta(hours=3), 4)).id == a.id
    assert (await store.current_conversation("v2", NOW, 4)).id != a.id


async def test_new_conversation_after_four_hours(store):
    a = await store.current_conversation("v1", NOW, 4)
    b = await store.current_conversation("v1", NOW + timedelta(hours=4, minutes=1), 4)
    assert b.id != a.id
    assert b.messages == []


async def test_messages_keep_a_conversation_alive(store):
    a = await store.current_conversation("v1", NOW, 4)
    await store.append_messages(a.id, [{"role": "user", "content": "hi"}], NOW + timedelta(hours=3))
    assert (await store.current_conversation("v1", NOW + timedelta(hours=6), 4)).id == a.id


async def test_messages_round_trip_exactly(store):
    messages = [
        {"role": "user", "content": 'Podlałem żółtą różę 🌱\n"ok"'},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "abc=="},
                {"type": "fallback", "from": {"model": "a"}, "to": None},
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "change_cells",
                    "input": {"z": [[1, 2.5], []], "a": {}, "ok": True, "note": None, "": ""},
                },
            ],
        },
    ]
    a = await store.current_conversation("v1", NOW, 4)
    await store.append_messages(a.id, messages, NOW)
    loaded = (await store.current_conversation("v1", NOW, 4)).messages
    assert loaded == messages
    # Key order matters too: a changed order would break the prompt cache.
    assert list(loaded[1]["content"][2]["input"]) == ["z", "a", "ok", "note", ""]


async def test_messages_stay_in_order_across_appends(store):
    a = await store.current_conversation("v1", NOW, 4)
    for start in (0, 6, 12):
        batch = [{"role": "user", "content": str(n)} for n in range(start, start + 6)]
        await store.append_messages(a.id, batch, NOW)
    loaded = (await store.current_conversation("v1", NOW, 4)).messages
    assert [m["content"] for m in loaded] == [str(n) for n in range(18)]


async def test_ended_conversation_is_not_revived(store):
    a = await store.current_conversation("v1", NOW, 4)
    await store.end_conversation()
    await store.append_messages(a.id, [{"role": "user", "content": "late"}], NOW)
    b = await store.current_conversation("v1", NOW, 4)
    assert b.id != a.id
    assert b.messages == []


# Edits


async def test_edits_round_trip_and_update(store):
    record = edit("e1", new_raw=None, status="writing")
    await store.save_edit(record)
    await store.save_edit(edit("other", run_id="r2"))
    assert await store.edits_for_run("r1") == [record]
    await store.save_edit(edit("e1"))
    assert await store.edits_for_run("r1") == [edit("e1")]
    assert await store.edits_for_run("none") == []


async def test_latest_group(store):
    assert await store.latest_group() == []
    await store.save_edit(edit("a1", "old", NOW))
    await store.save_edit(edit("b1", "new", NOW + timedelta(minutes=1)))
    await store.save_edit(edit("b2", "new", NOW + timedelta(minutes=1), cell="D6"))
    await store.save_edit(edit("c1", "failed", NOW + timedelta(minutes=2), status="failed"))
    assert [e.id for e in await store.latest_group()] == ["b1", "b2"]


async def test_undo_claimed_once(store):
    await store.save_edit(edit("a1", "old", NOW))
    await store.save_edit(edit("b1", "new", NOW + timedelta(minutes=1)))
    await store.save_edit(edit("b2", "new", NOW + timedelta(minutes=1)))
    assert await store.claim_undo("new", [])
    assert not await store.claim_undo("new", [])
    assert not await store.claim_undo("missing", [])
    assert [e.id for e in await store.latest_group()] == ["a1"]
    assert {e.id: e.status for e in await store.edits_for_run("r1")} == {
        "a1": "applied",
        "b1": "undone",
        "b2": "undone",
    }


async def test_simultaneous_undo_has_one_winner(store):
    await store.save_edit(edit("a1"))
    assert len(await claim_at_once(lambda: store.claim_undo("g1", []))) == 1


async def test_newest_group_includes_unsettled_edits(store):
    assert await store.newest_group() == []
    minute = timedelta(minutes=1)
    await store.save_edit(edit("a1", "old", NOW))
    await store.save_edit(edit("b1", "unsure", NOW + minute, status="unknown"))
    await store.save_edit(edit("b2", "unsure", NOW + minute, cell="D6", status="applied"))
    await store.save_edit(edit("b3", "unsure", NOW + minute, cell="D7", status="failed"))
    await store.save_edit(edit("c1", "cut off", NOW + 2 * minute, status="writing"))
    await store.save_edit(edit("d1", "failed", NOW + 3 * minute, status="failed"))
    await store.save_edit(edit("e1", "undone", NOW + 4 * minute, status="undone"))
    assert [e.id for e in await store.newest_group()] == ["c1"]
    await store.save_edit(edit("c1", "cut off", NOW + 2 * minute, status="failed"))
    assert [e.id for e in await store.newest_group()] == ["b1", "b2"]


async def test_newest_group_ignores_added_tabs(store):
    await store.save_edit(edit("t0", "first tab", NOW, cell=""))
    assert await store.newest_group() == []
    await store.save_edit(edit("a1", "old", NOW + timedelta(minutes=1)))
    await store.save_edit(edit("t1", "tab", NOW + timedelta(minutes=2), cell=""))
    assert [e.id for e in await store.newest_group()] == ["a1"]


async def test_undo_claim_saves_its_records(store):
    await store.save_edit(edit("a1"))
    undo = edit("undo-a1", "undo-r1", NOW + timedelta(minutes=1), run_id="r2", status="writing")
    assert await store.claim_undo("g1", [undo])
    assert [e.status for e in await store.edits_for_run("r1")] == ["undone"]
    assert await store.edits_for_run("r2") == [undo]
    assert await store.newest_group() == [undo]


async def test_refused_undo_claim_saves_nothing(store):
    await store.save_edit(edit("a1", status="undone"))
    assert not await store.claim_undo("g1", [edit("undo-a1", "undo-r1", run_id="r2")])
    assert await store.edits_for_run("r2") == []


async def test_edit_keeps_its_row_and_old_text(store):
    record = edit("e1", old_shown="1.12.2026", row=RowLabel("A5", "Monstera"))
    await store.save_edit(record)
    assert await store.edits_for_run("r1") == [record]


# Approvals and buttons


async def test_pending_claimed_once_and_expires(store):
    await store.save_pending(pending("p1", expires_at=NOW + timedelta(hours=24)))
    assert await store.claim_pending("p1", "approved", NOW)
    assert await store.claim_pending("p1", "approved", NOW) is None
    await store.save_pending(pending("p2", expires_at=NOW))
    assert await store.claim_pending("p2", "approved", NOW) is None


async def test_claimed_pending_holds_the_exact_edit(store):
    await store.save_pending(pending("p1"))
    claimed = await store.claim_pending("p1", "cancelled", NOW)
    expected = pending("p1")
    expected.status = "cancelled"
    assert claimed == expected
    assert await store.claim_pending("p1", "approved", NOW) is None
    assert await store.claim_pending("missing", "approved", NOW) is None


async def test_simultaneous_approvals_have_one_winner(store):
    await store.save_pending(pending("p1"))
    claims = await claim_at_once(lambda: store.claim_pending("p1", "approved", NOW))
    assert len(claims) == 1


async def test_file_request_claimed_once_and_expires(store):
    await store.save_file_request(PendingFile("n1", "Książki", ["tytuł", "autor"], LATER))
    claimed = await store.claim_file_request("n1", "approved", NOW)
    assert claimed == PendingFile("n1", "Książki", ["tytuł", "autor"], LATER, "approved", NOW)
    assert await store.claim_file_request("n1", "approved", NOW) is None
    assert await store.get_file_request("n1") == claimed
    assert await store.get_file_request("missing") is None
    await store.save_file_request(PendingFile("n2", "x", [], NOW))
    assert await store.claim_file_request("n2", "approved", NOW) is None


async def test_event_request_claimed_once_and_expires(store):
    await store.save_event_request(event_request("e1"))
    claimed = await store.claim_event_request("e1", "approved", NOW)
    assert claimed == replace(event_request("e1"), status="approved", claimed_at=NOW)
    assert await store.claim_event_request("e1", "approved", NOW) is None
    await store.save_event_request(event_request("e2", NOW))
    assert await store.claim_event_request("e2", "approved", NOW) is None
    assert await store.claim_event_request("missing", "approved", NOW) is None


async def test_simultaneous_taps_on_an_event_have_one_winner(store):
    await store.save_event_request(event_request("e1"))
    claims = await claim_at_once(lambda: store.claim_event_request("e1", "approved", NOW))
    assert len(claims) == 1


async def test_an_event_request_can_wait_again(store):
    await store.save_event_request(event_request("e1"))
    first = await store.claim_event_request("e1", "approved", NOW)
    await store.save_event_request(replace(first, status="waiting", claimed_at=None))
    assert await store.unfinished_claims(LATER, 300) == []
    second = await store.claim_event_request("e1", "approved", NOW + timedelta(minutes=1))
    assert second and second.expires_at == LATER
    assert not await store.finish_claim(first)
    assert await store.unfinished_claims(LATER, 300) == [second]


async def test_a_failed_tap_cannot_claim_its_event_request_again(store):
    """Telegram may deliver it once more, after the user read that nothing was done."""
    request = replace(event_request("e1"), failed_taps=["t1", "t2"])
    await store.save_event_request(request)
    assert await store.get_event_request("e1") == request
    for tap in ("t1", "t2"):
        assert await store.claim_event_request("e1", "approved", NOW, tap) is None
    assert await store.get_event_request("e1") == request
    claimed = await store.claim_event_request("e1", "approved", NOW, "t3")
    assert claimed and claimed.failed_taps == ["t1", "t2"]
    assert await store.get_event_request("missing") is None


async def test_notice_claimed_once(store):
    rows = [NoticeRow("f1", "Sheet1", "Philodendron ", "A8", "D8", "46381")]
    await store.save_notice(Notice("n1", "s1", rows, LATER))
    notice = await store.claim_notice("n1", NOW)
    assert notice == Notice("n1", "s1", rows, LATER, used=True, claimed_at=NOW)
    assert await store.claim_notice("n1", NOW) is None


def notice_row(text: str) -> NoticeRow:
    return NoticeRow("", "", "", "", "", text)


async def test_open_notices_are_neither_used_nor_expired(store):
    for id in ("n1", "n2"):
        await store.save_notice(Notice(id, "s1", [notice_row("a")], LATER))
    await store.save_notice(Notice("old", "s1", [], NOW))
    await store.claim_notice("n2", NOW)
    assert await store.open_notices(NOW) == [Notice("n1", "s1", [notice_row("a")], LATER)]


async def test_the_rows_of_a_notice_are_replaced_only_as_they_were_read(store):
    await store.save_notice(Notice("n1", "s1", [notice_row("a")], LATER))
    read = await store.get_notice("n1")
    assert await store.replace_rows(read, [notice_row("b")])
    assert (await store.get_notice("n1")).rows == [notice_row("b")]
    assert not await store.replace_rows(read, [notice_row("c")])
    # A tap that read the old rows doesn't use them.
    copy = schedule("snooze-n1", LATER)
    assert await store.claim_notice("n1", NOW, [copy], read=read.rows) is None
    assert await store.schedules() == []
    now = await store.get_notice("n1")
    assert await store.claim_notice("n1", NOW, [copy], read=now.rows)
    assert not await store.replace_rows(now, [notice_row("c")])
    assert not await store.replace_rows(Notice("gone", "s1", [], LATER), [])
    assert (await store.get_notice("n1")).rows == [notice_row("b")]


async def test_notice_expires(store):
    await store.save_notice(Notice("n1", "s1", [], NOW))
    assert await store.claim_notice("n1", NOW) is None


async def test_pending_keeps_its_rows(store):
    request = pending("p1")
    request.rows = [RowLabel("A5", "Monstera"), RowLabel("A6", "Fern")]
    await store.save_pending(request)
    claimed = await store.claim_pending("p1", "approved", NOW)
    assert claimed.rows == request.rows


async def test_prompt_and_notice_are_read_without_a_claim(store):
    prompt = Prompt("c1", ["All"], LATER, question="Which ones?", request="Podlałem kwiaty")
    notice = Notice("n1", "s1", [], LATER)
    await store.save_prompt(prompt)
    await store.save_notice(notice)
    assert await store.get_prompt("c1") == prompt
    assert await store.get_notice("n1") == notice
    assert await store.get_prompt("gone") is None
    assert await store.get_notice("gone") is None
    await store.save_prompt(replace(prompt, used=True))
    assert (await store.get_prompt("c1")).used


async def test_claims_left_unfinished_are_found(store):
    await store.save_pending(pending("p1"))
    await store.save_file_request(PendingFile("f1", "Books", ["title"], LATER))
    await store.save_event_request(event_request("e1"))
    await store.save_notice(Notice("n1", "s1", [], LATER))
    await store.save_notice(Notice("untouched", "s1", [], LATER))
    claimed = [
        await store.claim_pending("p1", "approved", NOW),
        await store.claim_file_request("f1", "approved", NOW),
        await store.claim_event_request("e1", "approved", NOW),
        await store.claim_notice("n1", NOW),
    ]
    assert await store.unfinished_claims(NOW + timedelta(seconds=299), 300) == []
    later = NOW + timedelta(seconds=300)
    found = await store.unfinished_claims(later, 300)
    assert sorted(found, key=lambda c: c.id) == sorted(claimed, key=lambda c: c.id)
    for claim in claimed:
        assert await store.finish_claim(claim)
        assert not await store.finish_claim(claim)
    assert await store.unfinished_claims(later, 300) == []
    # Finishing a claim doesn't bring the button back.
    assert await store.claim_notice("n1", NOW) is None


async def test_cancelled_requests_have_nothing_left_to_finish(store):
    await store.save_pending(pending("p1"))
    await store.save_file_request(PendingFile("f1", "Books", ["title"], LATER))
    await store.save_event_request(event_request("e1"))
    await store.claim_pending("p1", "cancelled", NOW)
    await store.claim_file_request("f1", "cancelled", NOW)
    await store.claim_event_request("e1", "cancelled", NOW)
    assert await store.unfinished_claims(LATER, 300) == []


async def test_reopened_button_is_not_unfinished(store):
    await store.save_notice(Notice("n1", "s1", [], LATER))
    first = await store.claim_notice("n1", NOW)
    await store.save_notice(replace(first, used=False))
    assert await store.unfinished_claims(LATER, 300) == []
    # A late finish of the first claim leaves the second one alone.
    second = await store.claim_notice("n1", NOW + timedelta(minutes=1))
    assert not await store.finish_claim(first)
    assert await store.unfinished_claims(LATER, 300) == [second]


async def test_finishing_a_missing_claim_does_nothing(store):
    assert not await store.finish_claim(Notice("gone", "s1", [], LATER, True, NOW))


async def test_notice_claim_saves_the_snoozed_copies(store):
    later = NOW + timedelta(hours=1)
    copies = [schedule("snooze-n1", later), schedule("snooze-n1-2", later)]
    await store.save_notice(Notice("n1", "s1", [], LATER))
    assert await store.claim_notice("n1", NOW, copies)
    assert await store.schedules() == copies
    assert await store.unfinished_claims(LATER, 300) == []
    # A second tap must not bring them back once they were sent or cancelled.
    for copy in copies:
        await store.delete_schedule(copy.id)
    assert await store.claim_notice("n1", NOW, copies) is None
    assert await store.schedules() == []


@pytest.mark.parametrize(
    ("record", "added"),
    [
        (Run("r1", "chat", "running", NOW), {"request", "actions"}),
        (edit("e1"), {"old_shown", "row"}),
        (pending("p1"), {"rows", "claimed_at"}),
        (PendingFile("f1", "Books", [], LATER), {"claimed_at", "failed_taps"}),
        (Prompt("c1", ["All"], LATER), {"question", "request"}),
        (Notice("n1", "s1", [], LATER), {"claimed_at", "failed_taps"}),
    ],
)
def test_records_saved_before_a_field_existed_still_load(record, added):
    doc = to_doc(record)
    assert added <= doc.keys()
    old = {k: v for k, v in doc.items() if k not in added}
    assert from_doc(type(record), old) == record


# Facts and the one-off note


async def test_facts(store):
    assert await store.facts() == {}
    await store.set_fact("rośliny / plants.", "file f1")
    await store.set_fact("__x__", "1")
    await store.set_fact("__x__", "2")
    assert await store.facts() == {"rośliny / plants.": "file f1", "__x__": "2"}
    await store.delete_fact("rośliny / plants.")
    await store.delete_fact("missing")
    assert await store.facts() == {"__x__": "2"}


async def test_note_is_taken_once(store):
    assert await store.take_note() is None
    await store.add_note("The last request failed")
    assert await store.take_note() == "The last request failed"
    assert await store.take_note() is None


# Schedules


async def test_schedule_round_trip(store):
    full = schedule(
        "s1",
        next_at=datetime(2026, 12, 26, 9, 0, tzinfo=WARSAW),
        kind="sheet_check",
        repeat=Repeat("week", time(9, 0), [0, 4], None),
        check=SheetCheck("f1", "Sheet1", 3, "A", "E", "D", "water"),
    )
    await store.save_schedule(full)
    [loaded] = await store.schedules()
    assert loaded == full


def event_link(**fields) -> EventLink:
    values = {
        "series_id": "s1",
        "every": True,
        "original_start": "2026-12-25T09:30:00+00:00",
        "days_before": 1,
        "at": time(18, 0),
        "title": "Przegląd",
        "starts_at": NOW,
        "remind_at": LATER,
        "announced": {"2026-12-25T09:30:00+00:00": NOW, "2026-12-26": LATER},
        "looked_at": NOW,
        "series_zone": "Europe/Warsaw",
        "split_off": {"s1_R20270118T130000": "2027-01-18T14:00:00"},
    }
    return EventLink("c1", "e1", **(values | fields))


async def test_event_reminder_round_trip(store):
    full = schedule("s1", kind="event_reminder", event=event_link())
    await store.save_schedule(full)
    assert await store.schedules() == [full]
    assert await store.lease_due(NOW, 60) == [replace(full, lease_until=NOW + timedelta(0, 60))]


async def test_schedule_saved_before_event_reminders_still_loads(store):
    doc = to_doc(schedule("s1"))
    del doc["event"]
    if isinstance(store, MemoryStore):
        store._docs["schedules"]["s1"] = doc
    else:
        await store._schedules.document("s1").set(doc)
    assert await store.schedules() == [schedule("s1")]
    assert await store.lease_due(NOW, 60)
    assert await store.move_schedule("s1", NOW, LATER)
    assert await store.schedules() == [schedule("s1", LATER)]


async def test_a_failed_tap_cannot_claim_its_file_request_again(store):
    request = PendingFile("f1", "Books", [], LATER, failed_taps=["t1"])
    await store.save_file_request(request)
    assert await store.claim_file_request("f1", "approved", NOW, "t1") is None
    assert await store.get_file_request("f1") == request
    assert await store.claim_file_request("f1", "approved", NOW, "t2")


async def test_a_failed_tap_cannot_claim_its_notice_again(store):
    notice = Notice("n1", "s1", [notice_row("a")], LATER, failed_taps=["t1"])
    await store.save_notice(notice)
    assert await store.claim_notice("n1", NOW, tap="t1") is None
    assert await store.get_notice("n1") == notice
    assert await store.claim_notice("n1", NOW, tap="t2")


async def test_notice_saved_before_failed_taps_still_works(store):
    doc = to_doc(Notice("n1", "s1", [notice_row("a")], LATER))
    del doc["failed_taps"]
    if isinstance(store, MemoryStore):
        store._docs["notices"]["n1"] = doc
    else:
        await store._db.collection("notices").document("n1").set(doc)
    assert [n.failed_taps for n in await store.open_notices(NOW)] == [[]]
    claimed = await store.claim_notice("n1", NOW, tap="t1")
    assert claimed.failed_taps == [] and await store.finish_claim(claimed)


async def test_event_link_is_saved_with_the_move(store):
    await store.save_schedule(schedule("s1", kind="event_reminder", event=event_link()))
    sent = event_link(announced={"2026-12-27T09:30:00+00:00": LATER}, paused=True)
    # Someone else moved it first, so neither is saved.
    assert not await store.move_schedule(
        "s1", NOW - timedelta(minutes=1), LATER, sent, event_link()
    )
    [kept] = await store.schedules()
    assert (kept.next_at, kept.event) == (NOW, event_link())
    assert await store.move_schedule("s1", NOW, LATER, event=sent, read=event_link())
    [moved] = await store.schedules()
    assert (moved.next_at, moved.event) == (LATER, sent)
    # Without a link, the saved one stays.
    assert await store.move_schedule("s1", LATER, NOW)
    [moved] = await store.schedules()
    assert (moved.next_at, moved.event) == (NOW, sent)
    assert await store.move_schedule("s1", NOW, None, event=sent, read=sent)
    assert await store.schedules() == []


async def test_event_link_is_saved_only_over_the_one_that_was_read(store):
    old, split = event_link(split_off={}), event_link()
    await store.save_schedule(schedule("s1", kind="event_reminder", event=old))
    [read] = await store.lease_due(NOW, 60)
    # Someone else saves a link while the tick works with the old one. The time stays.
    assert await store.move_schedule("s1", NOW, NOW, event=split, read=read.event)
    assert not await store.move_schedule("s1", NOW, LATER, event=old, read=read.event)
    assert not await store.move_schedule("s1", NOW, None, read=read.event)
    [kept] = await store.schedules()
    assert (kept.next_at, kept.event) == (NOW, split)
    with pytest.raises(ValueError, match="read"):
        await store.move_schedule("s1", NOW, LATER, event=old)
    with pytest.raises(ValueError, match="read"):
        await store.move_schedule("s1", NOW, None)
    assert await store.move_schedule("s1", NOW, None, read=kept.event)
    assert await store.schedules() == []


async def test_a_split_is_not_saved_while_a_tick_holds_the_schedule(store):
    old, split = event_link(split_off={}), event_link()
    await store.save_schedule(schedule("s1", kind="event_reminder", event=old))
    save = partial(store.move_schedule, "s1", NOW, event=split, read=old)
    [held] = await store.lease_due(NOW, 60)
    assert not await save(NOW, free_at=NOW + timedelta(seconds=59))
    assert await store.schedules() == [held]
    # The tick itself still can, which ends the lease.
    sent = replace(old, paused=True)
    assert await store.move_schedule("s1", NOW, NOW, event=sent, read=old)
    assert await store.move_schedule("s1", NOW, NOW, event=split, read=sent, free_at=NOW)
    # A tick that died holds it only until its lease ends.
    await store.lease_due(NOW, 60)
    ended = NOW + timedelta(seconds=60)
    assert await store.move_schedule("s1", NOW, NOW, event=old, read=split, free_at=ended)


async def test_event_link_saved_before_a_field_was_added_counts_as_the_one_read(store):
    link = event_link(split_off={}, series_zone="")
    doc = to_doc(schedule("s1", kind="event_reminder", event=link))
    del doc["event"]["split_off"], doc["event"]["series_zone"]
    if isinstance(store, MemoryStore):
        store._docs["schedules"]["s1"] = doc
    else:
        await store._schedules.document("s1").set(doc)
    [read] = await store.schedules()
    assert await store.move_schedule("s1", NOW, LATER, event=event_link(), read=read.event)


async def test_simultaneous_saves_of_a_link_have_one_winner(store):
    await store.save_schedule(schedule("s1", kind="event_reminder", event=event_link()))
    links = [event_link(title=title) for title in ("one", "two")]
    saved = await asyncio.gather(
        *(
            settled(partial(store.move_schedule, "s1", NOW, NOW, event=link, read=event_link()))
            for link in links
        )
    )
    assert sorted(saved) == [False, True]
    [kept] = await store.schedules()
    assert kept.event == links[saved.index(True)]


async def test_schedules_are_listed_by_next_time_and_deleted(store):
    await store.save_schedule(schedule("late", NOW + timedelta(days=1)))
    await store.save_schedule(schedule("early", NOW))
    assert [s.id for s in await store.schedules()] == ["early", "late"]
    assert await store.delete_schedule("early")
    assert not await store.delete_schedule("early")
    assert [s.id for s in await store.schedules()] == ["late"]


async def test_due_schedule_leased_once(store):
    await store.save_schedule(schedule("due", NOW))
    await store.save_schedule(schedule("future", NOW + timedelta(seconds=1)))
    [leased] = await store.lease_due(NOW, 60)
    assert (leased.id, leased.lease_until) == ("due", NOW + timedelta(seconds=60))
    await store.delete_schedule("future")
    assert await store.lease_due(NOW + timedelta(seconds=59), 60) == []
    assert [s.id for s in await store.lease_due(NOW + timedelta(seconds=60), 60)] == ["due"]


async def test_simultaneous_ticks_lease_once(store):
    await store.save_schedule(schedule("due", NOW))
    assert len(await claim_at_once(lambda: store.lease_due(NOW, 60))) == 1


async def test_schedule_moves_only_from_the_expected_time(store):
    tomorrow = NOW + timedelta(days=1)
    await store.save_schedule(schedule("s1", NOW))
    await store.lease_due(NOW, 60)
    assert not await store.move_schedule("s1", NOW - timedelta(minutes=1), tomorrow)
    assert not await store.move_schedule("s1", NOW - timedelta(minutes=1), None)
    assert await store.move_schedule("s1", NOW, tomorrow)
    [moved] = await store.schedules()
    assert moved == schedule("s1", tomorrow)  # and nobody holds it
    assert await store.move_schedule("s1", tomorrow, None)
    assert await store.schedules() == []


async def test_cancelled_schedule_is_not_brought_back(store):
    await store.save_schedule(schedule("s1", NOW))
    await store.delete_schedule("s1")
    assert not await store.move_schedule("s1", NOW, NOW + timedelta(days=1))
    assert await store.update_schedule("s1", title="new") is None
    assert await store.schedules() == []


async def test_update_changes_only_the_given_fields(store):
    tomorrow = NOW + timedelta(days=1)
    await store.save_schedule(schedule("s1", NOW, repeat=Repeat("day", time(9, 0))))
    await store.move_schedule("s1", NOW, tomorrow)
    updated = await store.update_schedule("s1", title="new", repeat=Repeat("week", time(8), [1]))
    [loaded] = await store.schedules()
    assert loaded == updated
    assert (loaded.title, loaded.repeat) == ("new", Repeat("week", time(8), [1]))
    assert (loaded.next_at, loaded.text) == (tomorrow, "call")
    with pytest.raises(TypeError):
        await store.update_schedule("s1", tittle="x")


async def test_update_of_the_time_wins_over_a_send_in_progress(store):
    moved = datetime(2026, 12, 27, 9, 0, tzinfo=WARSAW)
    await store.save_schedule(schedule("s1", NOW))
    await store.lease_due(NOW, 60)
    # A new title leaves the schedule held, or it would be sent twice.
    assert (await store.update_schedule("s1", title="new")).lease_until
    updated = await store.update_schedule("s1", next_at=moved)
    assert (updated.next_at, updated.lease_until) == (moved, None)
    assert not await store.move_schedule("s1", NOW, None)
    assert [s.next_at for s in await store.schedules()] == [moved]


async def test_simultaneous_move_and_cancel_leave_nothing(store):
    await store.save_schedule(schedule("s1", NOW))
    await asyncio.gather(
        settled(lambda: store.move_schedule("s1", NOW, NOW + timedelta(days=1))),
        settled(lambda: store.delete_schedule("s1")),
    )
    assert await store.schedules() == []


async def test_returned_records_are_copies(store):
    await store.save_schedule(schedule("s1"))
    [s] = await store.schedules()
    s.title = "changed"
    assert (await store.schedules())[0].title == "title s1"


async def test_notes_add_up_and_stay_short(store):
    await store.add_note("one")
    await store.add_note("two")
    assert await store.take_note() == "one\ntwo"
    await store.add_note("x" * 5000 + "end")
    note = await store.take_note()
    assert len(note) == 2000 and note.endswith("end")


async def test_simultaneous_notes_are_all_kept(store):
    await asyncio.gather(*(store.add_note(text) for text in "abcdefgh"))
    assert sorted((await store.take_note()).split("\n")) == list("abcdefgh")
