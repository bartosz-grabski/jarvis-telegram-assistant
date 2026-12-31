"""Reminders, sheet checks and their buttons, and the every-minute tick. Claude isn't used here."""

import asyncio
import logging
from calendar import monthrange
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from google.auth.exceptions import GoogleAuthError, TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error
from pydantic import TypeAdapter

from assistant.calendars import Calendars, unconfirmed
from assistant.config import Limits
from assistant.drive import NotInFolder
from assistant.logs import describe_error
from assistant.models import (
    CellChange,
    Notice,
    NoticeRow,
    PendingEdit,
    PendingEvent,
    PendingFile,
    Repeat,
    Reply,
    Run,
    Schedule,
    SheetCheck,
)
from assistant.sheets import SheetError, Sheets
from assistant.store import ACTIVE_RUN_SECONDS, Claimed, Store
from assistant.telegram import Button, Telegram, TelegramError, split_text

logger = logging.getLogger(__name__)

DAY_ZERO = date(1899, 12, 30)  # Sheets stores a date as the days since then.
LEASE_SECONDS = 120
STUCK_AFTER_LIMIT = 60  # seconds
LATE = timedelta(minutes=5)
RETRY_GOOGLE_FOR = timedelta(hours=1)
SNOOZE = timedelta(hours=1)
DROP_REPLY_AFTER = timedelta(hours=24)
DEFAULT_LIMITS = Limits()
HANDLED = "That button was already used or has expired."

_schedule_json = TypeAdapter(Schedule)


class NotSaved(Exception):
    """Nothing was saved and the button still works. The message is fit to show the user."""


@dataclass(frozen=True)
class _Due:
    rows: list[NoticeRow]
    lines: list[str]


# Times


def next_time(repeat: Repeat, after: datetime, zone: ZoneInfo) -> datetime:
    """The first run later than `after`, in local time."""
    if repeat.every == "week" and not repeat.weekdays:
        raise ValueError("A weekly schedule needs at least one weekday")
    if repeat.every == "month" and not repeat.day:
        raise ValueError("A monthly schedule needs a day")
    day = after.astimezone(zone).date()
    while not (_runs_on(repeat, day) and _is_later(_local(day, repeat.at, zone), after)):
        day += timedelta(days=1)
    return _local(day, repeat.at, zone)


def _runs_on(repeat: Repeat, day: date) -> bool:
    match repeat.every:
        case "week":
            return day.weekday() in repeat.weekdays
        case "month":
            return day.day == min(repeat.day or 0, monthrange(day.year, day.month)[1])
    return True


def _is_later(a: datetime, b: datetime) -> bool:
    # Python ignores clock changes when both times are in the same zone.
    return a.astimezone(UTC) > b.astimezone(UTC)


def _local(day: date, at: time, zone: ZoneInfo) -> datetime:
    """A time skipped by a clock change moves forward by the hour that was skipped."""
    return datetime.combine(day, at, zone).astimezone(UTC).astimezone(zone)


def _tomorrow(schedule: Schedule, now: datetime, zone: ZoneInfo) -> datetime:
    at = schedule.repeat.at if schedule.repeat else schedule.next_at.astimezone(zone).time()
    return _local(now.astimezone(zone).date() + timedelta(days=1), at, zone)


class Schedules:
    """Buttons sent: done:<notice ID>, snooze:<notice ID> and tomorrow:<notice ID>."""

    def __init__(
        self,
        store: Store,
        sheets: Sheets,
        telegram: Telegram,
        clock: Callable[[], datetime],
        limits: Limits = DEFAULT_LIMITS,
        *,
        zone: ZoneInfo,
        calendars: Calendars | None = None,
    ) -> None:
        self._store = store
        self._sheets = sheets
        self._telegram = telegram
        self._clock = clock
        self._limits = limits
        self._zone = zone
        self._calendars = calendars

    def _show(self, at: datetime) -> str:
        return f"{at.astimezone(self._zone):%Y-%m-%d %H:%M}"

    # Tick

    async def tick(self) -> None:
        """Send what is due and report work that was cut off.

        Raises only if the store can't be read.
        """
        now = self._clock()
        due = await self._store.lease_due(now, LEASE_SECONDS)
        await asyncio.gather(*(self._run(schedule, now) for schedule in due))
        for run in await self._store.stuck_runs(now, self._limits.stop + STUCK_AFTER_LIMIT):
            await self._report_stuck(run, now)
        # By then the request that claimed the button has ended.
        for claimed in await self._store.unfinished_claims(now, ACTIVE_RUN_SECONDS):
            await self._report_cut_off(claimed, now)
        # Last, because the reports above are sent as replies too.
        for reply in await self._store.lease_replies(now, LEASE_SECONDS):
            await self._send_reply(reply, now)

    async def _run(self, schedule: Schedule, now: datetime) -> None:
        """If this fails before the schedule moves, it runs again when the lease ends."""
        if schedule.kind == "event_reminder":
            # It would be sent without a look at the event, and then deleted.
            logger.error("Schedule %s is an event reminder, which can't be sent yet", schedule.id)
            return
        try:
            try:
                next_at = await self._send(schedule, now)
            except TelegramError as error:
                # A reminder that stays undelivered is worth an email.
                level = logging.ERROR if now - schedule.next_at >= LATE else logging.WARNING
                logger.log(level, "Schedule %s was not delivered: %s", schedule.id, error)
                next_at = schedule.next_at
            # Does nothing if the schedule was cancelled or moved in the meantime.
            await self._store.move_schedule(schedule.id, schedule.next_at, next_at)
        except Exception as error:
            logger.error("Schedule %s failed: %s", schedule.id, describe_error(error))

    async def _send(self, schedule: Schedule, now: datetime) -> datetime | None:
        """Send the message, if any. Returns when to run next, or None if finished."""
        try:
            next_at = next_time(schedule.repeat, now, self._zone) if schedule.repeat else None
            due = await self._find_due(schedule.check, now) if schedule.check else None
        except Exception as error:
            if _is_temporary(error) and now - schedule.next_at < RETRY_GOOGLE_FOR:
                logger.warning("Schedule %s will retry: %s", schedule.id, type(error).__name__)
                return schedule.next_at
            return await self._report_broken(schedule, now, error)

        if due and not due.lines:
            return next_at
        late = now - schedule.next_at >= LATE
        lines = [f"Late: this was due {self._show(schedule.next_at)}."] if late else []
        if schedule.check and due:
            lines += [schedule.title, f"{schedule.check.label}:", *due.lines]
        else:
            lines.append(f"Reminder: {schedule.text or schedule.title}")
        rows = due.rows if due else []
        # With only unreadable dates there is nothing to mark as done.
        buttons = await self._buttons(schedule, rows, now) if rows or not due else None
        await self._announce(schedule, now, "\n".join(lines), buttons)
        return next_at

    async def _announce(
        self,
        schedule: Schedule,
        now: datetime,
        text: str,
        buttons: list[list[Button]] | None = None,
    ) -> None:
        """Send a schedule's message, and leave a note so that Claude understands replies to it."""
        await self._telegram.send(text, buttons)
        await self._tell_claude(
            f'At {self._show(now)} the app sent this for "{schedule.title}":\n{text}'
        )

    async def _tell_claude(self, text: str) -> None:
        """A failure must not repeat what the note is about."""
        try:
            await self._store.add_note(text)
        except Exception as error:
            logger.warning("A note was not saved: %s", type(error).__name__)

    async def _buttons(
        self, schedule: Schedule, rows: list[NoticeRow], now: datetime
    ) -> list[list[Button]]:
        expires_at = now + timedelta(hours=self._limits.approval_hours)
        rows = [*rows, _copy_for_snooze(schedule)]
        notice = Notice(uuid4().hex, schedule.id, rows, expires_at)
        # Saved first, because a button can be tapped as soon as it arrives.
        await self._store.save_notice(notice)
        later = ("Tomorrow", "tomorrow") if schedule.check else ("Snooze", "snooze")
        return [[Button("Done", f"done:{notice.id}"), Button(later[0], f"{later[1]}:{notice.id}")]]

    async def _report_broken(self, schedule: Schedule, now: datetime, error: Exception) -> datetime:
        """Say so once, and try again tomorrow."""
        explained = isinstance(error, SheetError | NotInFolder)
        level = logging.WARNING if explained else logging.ERROR
        logger.log(level, "Schedule %s is broken: %s", schedule.id, describe_error(error))
        reason = str(error) if explained else "Something went wrong while reading it."
        next_at = _tomorrow(schedule, now, self._zone)
        text = f"I couldn't run {schedule.title}. {reason} I'll try again on {self._show(next_at)}."
        await self._announce(schedule, now, text)
        return next_at

    async def _find(self, schedule_id: str) -> Schedule | None:
        return next((s for s in await self._store.schedules() if s.id == schedule_id), None)

    async def _find_due(self, check: SheetCheck, now: datetime) -> _Due:
        """Rows due by today's local date, and lines about dates that are missing or unreadable.

        Missing dates are mentioned only along with something else: some may be left out on purpose.
        """
        first = check.header_row + 1
        name_col, due_col, done_col = (
            c.upper() for c in (check.name_col, check.due_col, check.done_col)
        )
        columns = [f"{c}{first}:{c}" for c in (name_col, due_col, done_col)]
        cells = await self._sheets.cells(check.file_id, check.tab, columns)
        today = (now.astimezone(self._zone).date() - DAY_ZERO).days

        rows, lines, unreadable, undated = [], [], [], []
        dates = 0
        for number in sorted(int(c[len(name_col) :]) for c in cells if _column(c) == name_col):
            name = cells[f"{name_col}{number}"].shown.strip()
            due = cells.get(f"{due_col}{number}")
            if not name:
                continue
            if not due or not due.shown.strip():
                undated.append(name)
                continue
            if isinstance(due.raw, str | bool):
                unreadable.append(f"- {name} ({due.shown})")
                continue
            dates += 1
            if int(due.raw) > today:
                continue
            done = cells.get(f"{done_col}{number}")
            rows.append(
                NoticeRow(
                    file_id=check.file_id,
                    tab=check.tab,
                    name=name,
                    name_cell=f"{name_col}{number}",
                    done_cell=f"{done_col}{number}",
                    done_value=done.shown if done else "",
                )
            )
            lines.append(f"- {name} ({due.shown})")
        if cells and not dates and not unreadable:
            # Most likely a column was moved. Staying quiet would hide that.
            raise SheetError(f"I found no dates in column {due_col} of the tab {check.tab}.")
        if unreadable:
            lines += ["I couldn't read these dates:", *unreadable]
        if lines and undated:
            lines.append(f"No date in column {due_col}: {', '.join(undated)}.")
        return _Due(rows, lines)

    # Cut off work and undelivered replies

    async def _report_stuck(self, run: Run, now: datetime) -> None:
        try:
            text = f"The request from {self._show(run.started_at)}"
            text += f' ("{run.request}")' if run.request else ""
            text += " stopped without finishing"
            text += f", at step: {run.step}." if run.step else "."
            text += f"\n{await self._finished_work(run)}"
            # Stored before the run is closed, so that it is sent even if Telegram fails now. It
            # has its own ID, because the run's answer may be waiting under the run's ID.
            await self._store.save_reply(Reply(f"stuck:{run.id}", text, now, now))
            await self._store.finish_run(run.id, "failed")
            logger.error(
                "Run %s (%s) was still running past its limit, at step: %s",
                run.id,
                run.trigger,
                run.step,
            )
            await self._tell_claude(text)
        except Exception as error:
            logger.error("Stuck run %s was not reported: %s", run.id, describe_error(error))

    async def _finished_work(self, run: Run) -> str:
        edited = await self._sheets.outcome(run.id)
        if not run.actions:
            return edited
        actions = "\n".join(["Finished:", *run.actions])
        # Without edits, `edited` says that nothing was changed, which would mislead here.
        return f"{edited}\n{actions}" if await self._store.edits_for_run(run.id) else actions

    async def _report_cut_off(self, claimed: Claimed, now: datetime) -> None:
        """Settle a button whose work never ended, and say what is known about it."""
        try:
            if text := await self._describe_cut_off(claimed):
                await self._store.save_reply(Reply(f"claim:{claimed.id}", text, now, now))
            if await self._store.finish_claim(claimed) and text:
                logger.error("Button %s was cut off", claimed.id)
                await self._tell_claude(text)
        except Exception as error:
            logger.error("Button %s was not settled: %s", claimed.id, describe_error(error))

    async def _describe_cut_off(self, claimed: Claimed) -> str:
        """Empty if nothing can have been lost."""
        match claimed:
            case PendingEdit():
                cells = ", ".join(c.cell for c in claimed.changes)
                what = f"Approve for {claimed.file_name}, {claimed.tab}: {cells}"
                outcome = await self._sheets.outcome(f"approve:{claimed.id}")
            case PendingFile():
                what = f"Create for {claimed.name}"
                outcome = "Please check the folder before asking again."
            case PendingEvent():
                what = f"{claimed.labels[0]} for {claimed.title}"
                calendars = self._calendars
                outcome = await calendars.outcome(claimed) if calendars else unconfirmed(claimed)
            case Notice():
                rows = [r for r in claimed.rows if r.file_id]
                if not rows:
                    return ""
                what = f"The button you tapped for {_names(rows)}"
                outcome = await self._sheets.outcome(f"done:{claimed.id}")
        return f"{what} may not have finished.\n{outcome}"

    async def _send_reply(self, reply: Reply, now: datetime) -> None:
        """If this fails, the parts not yet sent are tried again when the lease ends."""
        late = now - reply.at >= LATE
        mark = f"Late: this message is from {self._show(reply.at)}.\n" if late else ""
        parts = [part for part in split_text(mark + reply.text) if part.strip()]
        try:
            for number, part in enumerate(parts, 1):
                await self._telegram.send(part)
                if rest := parts[number:]:
                    await self._store.save_reply(replace(reply, text="\n".join(rest)))
            await self._store.remove_reply(reply.id)
        except TelegramError as error:
            level = logging.ERROR if late else logging.WARNING
            logger.log(level, "Reply %s was not delivered: %s", reply.id, error)
            if now - reply.at >= DROP_REPLY_AFTER:
                logger.error("Reply %s was given up", reply.id)
                await self._store.remove_reply(reply.id)
        except Exception as error:
            logger.error("Reply %s failed: %s", reply.id, describe_error(error))

    # Buttons

    async def done(self, notice_id: str, tapped_at: datetime) -> str:
        """Record the date of the tap for the rows listed. Raises NotSaved if that failed."""
        notice = await self._store.claim_notice(notice_id, tapped_at)
        if notice is None:
            return HANDLED
        rows = [r for r in notice.rows if r.file_id]
        if not rows:
            await self._finish(notice)
            return "Done."
        day = tapped_at.astimezone(self._zone).date().isoformat()
        run_id = f"done:{notice.id}"
        try:
            reply = await self._record(run_id, rows, day)
        except Exception as error:
            logger.warning("Done %s failed: %s", notice.id, type(error).__name__)
            return await self._recover(run_id, notice, rows, day, error)
        await self._finish(notice)
        return reply

    async def _finish(self, notice: Notice) -> None:
        """The work is over even if this fails. Then /tick reports it once more."""
        try:
            await self._store.finish_claim(notice)
        except Exception as error:
            logger.warning("Button %s was not closed: %s", notice.id, type(error).__name__)

    async def _record(self, run_id: str, rows: list[NoticeRow], day: str) -> str:
        # All rows of a notice come from one check, so they share a tab.
        file_id, tab = rows[0].file_id, rows[0].tab
        names, done = [r.name_cell for r in rows], [r.done_cell for r in rows]
        cells = await self._sheets.cells(file_id, tab, names + done)
        now = {cell: value.shown.strip() for cell, value in cells.items()}
        if any(now.get(r.name_cell, "") != r.name for r in rows):
            return "The rows have moved since this message. Nothing was recorded. Tell me instead."

        same = [r for r in rows if now.get(r.done_cell, "") == r.done_value.strip()]
        skipped = [r for r in rows if r not in same]
        note = f"Skipped, updated since: {_names(skipped)}." if skipped else ""
        if not same:
            return note
        changes = [CellChange(r.done_cell, r.done_value, day) for r in same]
        result = await self._sheets.change(run_id, file_id, tab, changes)
        match result.status:
            case "applied":
                reply = f"Recorded {day} for: {_names(same)}."
            case "needs_approval":
                await self._ask_approval(result.pending_id or "", result.detail, same, day)
                reply = "This needs your approval. See the message below."
            case "unknown":
                reply = result.detail
            case _:
                raise NotSaved(f"{result.detail} Nothing was recorded. Tap Done to try again.")
        return f"{reply} {note}".strip()

    async def _ask_approval(
        self, pending_id: str, detail: str, rows: list[NoticeRow], day: str
    ) -> None:
        file_id, tab = rows[0].file_id, rows[0].tab
        file = (await self._sheets.read(file_id, tab, "A1"))["file"]
        lines = [f'{r.name}, {r.done_cell}: "{r.done_value}" -> "{day}"' for r in rows]
        approve = Button("Approve", f"approve:{pending_id}")
        cancel = Button("Cancel", f"cancel:{pending_id}")
        await self._telegram.send(
            "\n".join([f"{file}, {tab}", *lines, "", detail]), [[approve, cancel]]
        )

    async def _recover(
        self, run_id: str, notice: Notice, rows: list[NoticeRow], day: str, error: Exception
    ) -> str:
        """The write may have reached the sheet before the error, so check first."""
        unsure = "I couldn't confirm whether this was saved. Please check the sheet."
        try:
            await self._sheets.reconcile(run_id)
            edits = await self._store.edits_for_run(run_id)
        except Exception:
            return unsure  # The claim stays open, so /tick checks again and reports.
        if any(e.status == "unknown" for e in edits):
            await self._finish(notice)
            return unsure
        if saved := {e.cell for e in edits if e.status == "applied"}:
            await self._finish(notice)
            return f"Recorded {day} for: {_names([r for r in rows if r.done_cell in saved])}."
        await self._store.save_notice(replace(notice, used=False, claimed_at=None))
        if isinstance(error, NotSaved):
            raise error
        reason = str(error) if isinstance(error, SheetError | NotInFolder) else "That didn't work."
        raise NotSaved(f"{reason} Nothing was recorded. Tap Done to try again.") from error

    async def snooze(self, id: str, until: datetime | None = None) -> str:
        """Send a notice's message again, or move a schedule's next run.

        Without `until`, a reminder waits an hour and a sheet check until tomorrow. Raises
        NotSaved if that failed.
        """
        now = self._clock()
        try:
            notice = await self._store.get_notice(id)
            if notice is None:
                return await self._postpone(id, until, now)
            sent = _schedule_json.validate_json(notice.rows[-1].done_value)
            until = until or self._snooze_until(sent, now)
            original = await self._find(notice.schedule_id)
            # A run that isn't in the future is the one just sent, about to be moved or deleted.
            if original and now < original.next_at <= until:
                claimed = await self._store.claim_notice(id, now)
                until = original.next_at
                if claimed:
                    await self._finish(claimed)
            else:
                copy = replace(
                    sent, id=f"snooze-{id}", next_at=until, repeat=None, lease_until=None
                )
                claimed = await self._store.claim_notice(id, now, copy)
        except Exception as error:
            logger.warning("Snooze %s failed: %s", id, type(error).__name__)
            raise NotSaved("I couldn't save that. Tap the button to try again.") from error
        return self._later(until) if claimed else HANDLED

    async def _postpone(self, schedule_id: str, until: datetime | None, now: datetime) -> str:
        schedule = await self._find(schedule_id)
        if schedule is None:
            return HANDLED
        until = until or self._snooze_until(schedule, now)
        moved = await self._store.update_schedule(schedule_id, next_at=until)
        return self._later(until) if moved else HANDLED

    def _snooze_until(self, schedule: Schedule, now: datetime) -> datetime:
        return _tomorrow(schedule, now, self._zone) if schedule.check else now + SNOOZE

    def _later(self, at: datetime) -> str:
        return f"I'll remind you on {self._show(at)}."


def _copy_for_snooze(schedule: Schedule) -> NoticeRow:
    """A last row without a file, holding the schedule: a one-off is deleted once sent."""
    copy = _schedule_json.dump_json(schedule).decode()
    return NoticeRow(file_id="", tab="", name="", name_cell="", done_cell="", done_value=copy)


def _is_temporary(error: Exception) -> bool:
    if isinstance(error, HttpError):
        return error.status_code == 429 or error.status_code >= 500
    if isinstance(error, GoogleAuthError):
        return isinstance(error, TransportError) or error.retryable
    return isinstance(error, OSError | HttpLib2Error)  # OSError includes TimeoutError.


def _column(cell: str) -> str:
    return cell.rstrip("0123456789")


def _names(rows: list[NoticeRow]) -> str:
    return ", ".join(r.name for r in rows)
