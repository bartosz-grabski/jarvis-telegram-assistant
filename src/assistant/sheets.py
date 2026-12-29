"""Reads and edits Google Sheets in the shared folder, with approval, logging and undo."""

import asyncio
import json
import logging
import re
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from assistant.config import Limits
from assistant.drive import DriveFile, Folder, NotInFolder, call_google
from assistant.models import CellChange, EditRecord, PendingEdit, RowLabel
from assistant.store import Store

SHEET_TYPE = "application/vnd.google-apps.spreadsheet"
MAX_ROWS = 200
MAX_COLUMNS = 40
# Keeps one read well under Firestore's 1 MiB limit for a stored message.
MAX_READ_CHARACTERS = 100_000
TAB_FIELDS = (
    "sheets(properties(title,sheetId,gridProperties(rowCount,columnCount)),"
    "merges(startRowIndex,endRowIndex,startColumnIndex,endColumnIndex))"
)
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,7})")
RANGE_PART = re.compile(r"([A-Z]{1,3})?([1-9][0-9]{0,7})?")
ISO_DATE = re.compile(r"\d{4}-\d\d-\d\d")
DAY_ZERO = date(1899, 12, 30)  # Sheets stores a date as the days since then.
# An undo is logged under the original record's ID with this prefix. Its group ID is the
# prefix, the original group's ID, a colon, and the original run's ID.
UNDO = "undo:"

ALREADY_HANDLED = "That change was already handled or expired."

logger = logging.getLogger(__name__)

type Position = tuple[int, int]  # row, column; both count from 1
type Status = Literal["applied", "needs_approval", "conflict", "failed", "unknown"]


class SheetError(Exception):
    """The request can't be carried out. The message is fit to show the user."""


@dataclass
class EditResult:
    """`failed`: Google saved nothing. `unknown`: it could not be checked."""

    status: Status
    detail: str
    group_id: str | None = None
    pending_id: str | None = None
    formulas: dict[str, str] = field(default_factory=dict)  # those the edit would replace, by cell
    brief: str = ""  # for the user, once applied: what was saved, and anything that looks wrong


@dataclass(frozen=True)
class CellValue:
    """`shown` is the text in the sheet. `raw` has dates as day numbers."""

    shown: str
    raw: str | int | float | bool


@dataclass(frozen=True)
class _Cell:
    """`raw` is what to write back to restore the cell: see _to_raw."""

    shown: str = ""
    raw: str = ""

    def holds(self, written: str) -> bool:
        return written == self.raw or self.shows(written) or self.raw == _day_number(written)

    def is_filled(self) -> bool:
        """By a formula in another cell, such as ARRAYFORMULA: it shows text but holds nothing."""
        return bool(self.shown.strip()) and not self.raw

    def shows(self, written: str) -> bool:
        # A leading apostrophe only marks text.
        return self.shown.strip() == written.strip().removeprefix("'")


@dataclass(frozen=True)
class _Tab:
    title: str
    id: int
    rows: int
    columns: int
    merges: list[dict]

    def contains(self, position: Position) -> bool:
        return position[0] <= self.rows and position[1] <= self.columns

    def hidden_by_merge(self, position: Position) -> bool:
        """Google drops values written to a merged area, except in its first cell."""
        row, column = position[0] - 1, position[1] - 1
        for merge in self.merges:
            top, left = merge.get("startRowIndex", 0), merge.get("startColumnIndex", 0)
            inside = top <= row < merge["endRowIndex"] and left <= column < merge["endColumnIndex"]
            if inside and (row, column) != (top, left):
                return True
        return False


class Sheets:
    def __init__(
        self,
        service: Any,
        folder: Folder,
        store: Store,
        limits: Limits,
        clock: Callable[[], datetime],
    ) -> None:
        self._service = service
        self._folder = folder
        self._store = store
        self._limits = limits
        self._clock = clock
        # Nothing else in this process edits between the check and the write.
        self._editing = asyncio.Lock()
        # Writes still running in a thread, by run ID.
        self._in_flight: dict[str, asyncio.Task] = {}

    # Reading

    async def read(
        self, file_id: str, tab: str | None = None, cell_range: str | None = None
    ) -> dict:
        """Rows as {cell: {"value", "formula"}}, without empty cells or formula text."""
        file, tabs = await self._open(file_id)
        chosen = _find_tab(tabs, tab) if tab is not None else tabs[0]
        first, last = _clip(cell_range or "A:ZZZ", chosen)
        rows: list[dict] = []
        truncated = False
        if first[0] <= last[0] and first[1] <= last[1]:
            end = (min(last[0], first[0] + MAX_ROWS - 1), min(last[1], first[1] + MAX_COLUMNS - 1))
            shown, formulas = await asyncio.gather(
                self._fetch(file_id, chosen.title, [_span(first, last)], "FORMATTED_VALUE"),
                self._fetch(file_id, chosen.title, [_span(first, end)], "FORMULA"),
            )
            truncated = any(v != "" and (r > end[0] or c > end[1]) for (r, c), v in shown.items())
            within = {p: v for p, v in shown.items() if p[0] <= end[0] and p[1] <= end[1]}
            rows, cut = _rows(within, formulas)
            truncated = truncated or cut
        return {
            "file": file.name,
            "tabs": [t.title for t in tabs],
            "tab": chosen.title,
            "rows": rows,
            "truncated": truncated,
        }

    async def formulas(self, file_id: str, tab: str, cells: list[str]) -> dict[str, str | None]:
        """The full formula in each cell, or None if it has none."""
        _, tabs = await self._open(file_id)
        chosen = _find_tab(tabs, tab)
        for cell in cells:
            if not chosen.contains(_position(cell)):
                raise SheetError(f"{cell} is outside the tab {chosen.title}.")
        found = await self._fetch(file_id, chosen.title, cells, "FORMULA")
        texts = {cell: str(found.get(_position(cell), "")) for cell in cells}
        return {cell: text if text.startswith("=") else None for cell, text in texts.items()}

    async def cells(self, file_id: str, tab: str, ranges: list[str]) -> dict[str, CellValue]:
        """The cells that aren't blank, by name. Ranges may be open, such as "E4:E"."""
        _, tabs = await self._open(file_id)
        chosen = _find_tab(tabs, tab)
        spans = [_clip(r, chosen) for r in ranges]
        wanted = [_span(a, b) for a, b in spans if a[0] <= b[0] and a[1] <= b[1]]
        if not wanted:
            return {}
        shown, raw = await asyncio.gather(
            self._fetch(file_id, tab, wanted, "FORMATTED_VALUE"),
            self._fetch(file_id, tab, wanted, "UNFORMATTED_VALUE"),
        )
        return {_name(p): CellValue(str(v), raw.get(p, "")) for p, v in shown.items() if v != ""}

    # Editing

    async def change(
        self, run_id: str, file_id: str, tab: str, changes: list[CellChange]
    ) -> EditResult:
        """Write all the changes or none. `expected` is the text now shown in the cell."""
        async with self._editing:
            try:
                file, tabs = await self._open(file_id)
                chosen = _find_tab(tabs, tab)
                for change in changes:
                    if not chosen.contains(_position(change.cell)):
                        raise SheetError(f"{change.cell} is outside the tab {tab}.")
                return await self._edit(run_id, file, chosen, changes)
            except (SheetError, NotInFolder) as error:
                return EditResult("conflict", str(error))

    async def append_row(
        self, run_id: str, file_id: str, tab: str, values: list[str]
    ) -> EditResult:
        """Fill the first row below everything shown in the tab, starting in column A."""
        async with self._editing:
            try:
                file, tabs = await self._open(file_id)
                chosen = _find_tab(tabs, tab)
                everything = _span((1, 1), (chosen.rows, chosen.columns))
                shown = await self._fetch(file_id, tab, [everything], "FORMATTED_VALUE")
                row = max((r for (r, _), v in shown.items() if str(v).strip()), default=0) + 1
                changes = [
                    CellChange(_name((row, column)), "", value)
                    for column, value in enumerate(values, 1)
                    if value.strip()
                ]
                missed = await self._missed_formulas(file_id, chosen, row, changes)
                result = await self._edit(run_id, file, chosen, changes)
                if missed and result.status in ("applied", "needs_approval"):
                    result.detail += (
                        f" Row {row - 1} has formulas in columns {', '.join(missed)}, "
                        f"which are left empty in row {row}."
                    )
                return result
            except (SheetError, NotInFolder) as error:
                return EditResult("conflict", str(error))

    async def _missed_formulas(
        self, file_id: str, tab: _Tab, row: int, changes: list[CellChange]
    ) -> list[str]:
        """The columns with a formula in the row above, but nothing in this row."""
        if row == 1:
            return []
        both = _span((row - 1, 1), (min(row, tab.rows), tab.columns))
        formulas = await self._fetch(file_id, tab.title, [both], "FORMULA")
        filled = {_position(c.cell) for c in changes}
        filled |= {position for position, value in formulas.items() if value != ""}
        return [
            _name((row, column)).removesuffix(str(row))
            for (r, column), value in sorted(formulas.items())
            if r == row - 1 and str(value).startswith("=") and (row, column) not in filled
        ]

    async def add_tab(
        self, run_id: str, file_id: str, title: str, headers: list[str]
    ) -> EditResult:
        """Add a tab with headers in row 1. It is logged, but undo can't remove it."""
        async with self._editing:
            try:
                file, tabs = await self._open(file_id)
            except (SheetError, NotInFolder) as error:
                return EditResult("conflict", str(error))
            if not title.strip():
                return EditResult("conflict", "The new tab needs a name.")
            if any(t.title.casefold() == title.casefold() for t in tabs):
                return EditResult("conflict", f"There is already a tab named {title}.")
            # Both requests succeed or neither does.
            sheet_id = secrets.randbelow(2**31 - 1) + 1
            cells = [{"userEnteredValue": {"stringValue": h}} for h in headers]
            size = {"rowCount": 1000, "columnCount": max(26, len(headers))}
            properties = {"sheetId": sheet_id, "title": title, "gridProperties": size}
            requests: list[dict] = [{"addSheet": {"properties": properties}}]
            if headers:
                start = {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0}
                update = {"start": start, "rows": [{"values": cells}], "fields": "userEnteredValue"}
                requests.append({"updateCells": update})
            request = self._service.spreadsheets().batchUpdate(
                spreadsheetId=file_id, body={"requests": requests}
            )
            group_id = uuid4().hex
            record = EditRecord(
                id=group_id,
                run_id=run_id,
                group_id=group_id,
                file_id=file_id,
                file_name=file.name,
                tab=title,
                cell="",
                old_raw="",
                new_input=", ".join(headers),
                new_raw=None,
                status="writing",
                at=self._clock(),
            )
            done = f"Added the tab {title} to {file.name}. Undo can't remove a tab."
            await self._save([record])
            return await self._write(run_id, [record], request, done)

    async def approve(self, run_id: str, pending_id: str) -> EditResult:
        async with self._editing:
            pending = await self._store.claim_pending(pending_id, "approved", self._clock())
            if pending is None:
                return EditResult("conflict", ALREADY_HANDLED)
            try:
                file, tabs = await self._open(pending.file_id)
                chosen = _find_tab(tabs, pending.tab)
                result = await self._edit(run_id, file, chosen, pending.changes, pending)
            except (SheetError, NotInFolder) as error:
                result = EditResult("conflict", str(error))
            except Exception:
                await self._finish(pending)  # The caller reports it.
                raise
            await self._finish(pending)
            return result

    async def _finish(self, pending: PendingEdit) -> None:
        try:
            await self._store.finish_claim(pending)
        except Exception as error:
            logger.warning("Claim %s was not finished: %s", pending.id, type(error).__name__)

    async def cancel(self, pending_id: str) -> bool:
        claimed = await self._store.claim_pending(pending_id, "cancelled", self._clock())
        return claimed is not None

    async def undo(self, run_id: str, skip: str | None = None) -> EditResult:
        """Restore the latest change that hasn't been undone, if its cells are untouched.

        A conflict about a change gives its group_id. Passing that as `skip` leaves the change as
        it is for good, and undoes the one before it.
        """
        async with self._editing:
            edits = await self._store.newest_group()
            if skip and edits and edits[0].group_id == skip:
                for edit in edits:
                    await self._store.save_edit(replace(edit, status="skipped"))
                edits = await self._store.newest_group()
            while any(e.status != "applied" for e in edits):
                if answer := await self._settle_newest(edits):
                    return answer
                edits = await self._store.newest_group()
            # An added tab is never undone, so it can be newer than the change found.
            latest = await self._store.latest_group()
            kept = "".join(
                f" The added tab {e.tab} stays, because I can't remove tabs."
                for e in latest
                if not e.cell
            )
            if not edits:
                return EditResult("conflict", f"There is nothing to undo.{kept}")
            first = edits[0]
            try:
                _, tabs = await self._open(first.file_id)
                chosen = _find_tab(tabs, first.tab)
            except (SheetError, NotInFolder) as error:
                return EditResult("conflict", str(error))
            labels = [e.row for e in edits if e.row]
            cells = [e.cell for e in edits]
            now = await self._look(first.file_id, chosen, cells + [r.cell for r in labels])
            if moved := _moved(labels, now):
                return EditResult("conflict", f"{moved} Nothing was undone.", first.group_id)
            changed = [
                e.cell
                for e in edits
                if not (
                    now[e.cell].holds(e.new_input)
                    if e.new_raw is None
                    else now[e.cell].raw == e.new_raw
                )
            ]
            if changed:
                detail = f"Changed since I wrote it: {', '.join(changed)}. Nothing was undone."
                return EditResult("conflict", detail, first.group_id)
            at = self._clock()
            records = [
                replace(
                    e,
                    id=UNDO + e.id,
                    run_id=run_id,
                    group_id=f"{UNDO}{e.group_id}:{e.run_id}",
                    old_raw=now[e.cell].raw,
                    old_shown=now[e.cell].shown,
                    new_input=e.old_raw,
                    new_raw=None,
                    status="writing",
                    at=at,
                )
                for e in edits
            ]
            request = self._values_request(
                first.file_id, first.tab, [(e.cell, _from_raw(e.old_raw)) for e in edits]
            )
            if not await self._store.claim_undo(first.group_id, records):
                return EditResult("conflict", "That change was already undone.")
            places = ", ".join(
                e.cell + (f" ({_short(e.row.text)})" if e.row else "") for e in edits
            )
            done = f"Restored in {first.file_name}, {first.tab}: {places}."
            result = await self._write(run_id, records, request, done)
            if result.status == "applied":
                after = await self._look_again(first.file_id, chosen, cells)
                result.detail += _wrong_formats(edits, after) + kept
            result.group_id = first.group_id
            return result

    async def _settle_newest(self, edits: list[EditRecord]) -> EditResult | None:
        """Find out what became of the newest group. None means that undo can go on.

        Undo must not reach an older change while the user may mean this one.
        """
        unsettled = [e for e in edits if e.status != "applied"]
        await self._settle(unsettled[0].run_id, unsettled)
        if unclear := [e for e in unsettled if e.status == "unknown"]:
            detail = f"I can't tell whether the latest change was saved: {_places(unclear)}."
            detail += " Please check the sheet. Nothing was undone."
            return EditResult("conflict", detail, unclear[0].group_id)
        if all(e.status == "undone" for e in edits):
            detail = f"The last undo had already worked: {_places(edits)}. Nothing else was undone."
            return EditResult("applied", detail)
        if all(e.status == "failed" and not e.id.startswith(UNDO) for e in edits):
            detail = f"The latest change was never saved: {_places(edits)}. Nothing was undone."
            return EditResult("conflict", f"{detail} Another undo would take the change before it.")
        return None

    async def reconcile(self, run_id: str) -> list[EditRecord]:
        """Settle the run's records left as `writing`, and return them.

        They end as `applied`, `failed` or `unknown`. A finished undo ends as `undone`.
        """
        edits = await self._store.edits_for_run(run_id)
        return await self._settle(run_id, [e for e in edits if e.status == "writing"])

    async def outcome(self, run_id: str) -> str:
        """What the run changed, in words for the user, after settling unfinished writes."""
        try:
            await self.reconcile(run_id)
            edits = await self._store.edits_for_run(run_id)
        except Exception as error:
            logger.warning("Edits of %s were not checked: %s", run_id, type(error).__name__)
            return "I couldn't check whether it changed anything. Please check the sheet."
        return describe_edits(edits) or "No files were changed."

    async def _edit(
        self,
        run_id: str,
        file: DriveFile,
        tab: _Tab,
        changes: list[CellChange],
        approved: PendingEdit | None = None,
    ) -> EditResult:
        """Check every cell, then write them together or ask for approval."""
        if not changes:
            raise SheetError("There is nothing to write.")
        positions = [_position(c.cell) for c in changes]
        if len(set(positions)) < len(positions):
            raise SheetError("The same cell is listed twice.")
        for change, position in zip(changes, positions, strict=True):
            if tab.hidden_by_merge(position):
                raise SheetError(f"{change.cell} is inside a merged area. Use its first cell.")

        cells = [c.cell for c in changes]
        now = await self._look(file.id, tab, cells, sorted({row for row, _ in positions}))
        if approved and (moved := _moved(approved.rows, now)):
            raise SheetError(f"{moved} Nothing was changed.")
        labels = {row: _label(row, now, cells) for row, _ in positions}
        wrong = [c for c in changes if c.expected.strip() != now[c.cell].shown.strip()]
        if wrong:
            found = "; ".join(
                f'{c.cell} holds "{now[c.cell].shown}", not "{c.expected}"' for c in wrong
            )
            raise SheetError(f"{found}. Nothing was changed.")

        formulas = {c.cell: now[c.cell].raw for c in changes if _is_formula(now[c.cell].raw)}
        filled = [c.cell for c in changes if now[c.cell].is_filled()]
        if approved:
            if new := [cell for cell in filled if cell not in approved.filled]:
                raise SheetError(
                    f"A formula in another cell now fills {', '.join(new)}. Nothing was changed."
                )
            for cell, formula in approved.formulas.items():
                if formulas.get(cell) != formula:
                    raise SheetError(f"The formula in {cell} has changed. Nothing was changed.")
        reasons = [f"{cell} holds a formula" for cell in formulas]
        reasons += [
            f"{cell} is filled by a formula in another cell, which would stop working"
            for cell in filled
        ]
        reasons += [f"{c.cell} would get a formula" for c in changes if _is_formula(c.new)]
        if reasons and not approved:
            pending = PendingEdit(
                id=uuid4().hex,
                file_id=file.id,
                file_name=file.name,
                tab=tab.title,
                changes=changes,
                expires_at=self._clock() + timedelta(hours=self._limits.approval_hours),
                rows=[label for label in labels.values() if label],
                formulas=formulas,
                filled=filled,
            )
            await self._store.save_pending(pending)
            detail = f"Needs approval: {'; '.join(reasons)}. Nothing was changed yet."
            if named := [f'row {n}: "{_short(r.text)}"' for n, r in labels.items() if r]:
                detail += f" It changes {', '.join(named)}."
            return EditResult("needs_approval", detail, pending_id=pending.id, formulas=formulas)

        tab = await self._grow(file.id, tab, positions)
        group_id = uuid4().hex
        at = self._clock()
        records = [
            EditRecord(
                id=f"{group_id}-{number:04}",
                run_id=run_id,
                group_id=group_id,
                file_id=file.id,
                file_name=file.name,
                tab=tab.title,
                cell=c.cell,
                old_raw=now[c.cell].raw,
                new_input=c.new,
                new_raw=None,
                status="writing",
                at=at,
                old_shown=now[c.cell].shown,
                row=labels[position[0]],
            )
            for number, (c, position) in enumerate(zip(changes, positions, strict=True))
        ]
        request = self._values_request(file.id, tab.title, [(c.cell, c.new) for c in changes])
        await self._save(records)
        result = await self._write(run_id, records, request, f"Saved in {file.name}, {tab.title}: ")
        if result.status == "applied":
            after = await self._look_again(file.id, tab, cells)
            saved, notes = _describe_saved(changes, now, after)
            result.detail += saved + notes
            result.brief = describe_briefly(records) + notes
        return result

    # Writing

    def _values_request(self, file_id: str, tab: str, values: list[tuple[str, Any]]) -> Any:
        data = [{"range": _quoted(tab, cell), "values": [[value]]} for cell, value in values]
        body = {
            "valueInputOption": "USER_ENTERED",
            "includeValuesInResponse": True,
            "responseValueRenderOption": "FORMULA",
            "data": data,
        }
        return self._service.spreadsheets().values().batchUpdate(spreadsheetId=file_id, body=body)

    async def _write(
        self, run_id: str, records: list[EditRecord], request: Any, done: str
    ) -> EditResult:
        """Send the request, and find out what happened if it fails.

        The records must be saved already. If saving their outcome fails, they are left as
        `writing` for reconcile, because an error here could lead to a second write.
        """
        task = asyncio.create_task(asyncio.to_thread(request.execute))
        self._in_flight[run_id] = task
        task.add_done_callback(lambda t: self._landed(run_id, t))
        group_id = records[0].group_id
        # Unlike wait_for, this leaves the write running and tracked if the run is cancelled.
        await asyncio.wait({task}, timeout=self._limits.google_call)
        if task.done() and task.exception() is None:
            # Google returns the cells as stored, so undo can tell whether they changed later.
            for record, item in zip(records, task.result().get("responses", []), strict=False):
                values = item["updatedData"].get("values") or [[""]]
                record.new_raw = _to_raw(values[0][0] if values[0] else "")
            for record in records:
                record.status = "undone" if record.id.startswith(UNDO) else "applied"
            outcome = self._save(records)
        else:
            outcome = self._settle(run_id, records)
        try:
            await outcome
        except Exception as error:
            logger.warning("Edits of %s were not logged: %s", run_id, type(error).__name__)
        statuses = {r.status for r in records}
        if statuses <= {"applied", "undone"}:
            return EditResult("applied", done, group_id)
        if statuses == {"failed"}:
            return EditResult("failed", "Google Sheets didn't save it. Nothing was changed.")
        cells = ", ".join(r.cell or r.tab for r in records)
        detail = f"I couldn't confirm whether this was saved: {cells}. Please check the sheet."
        return EditResult("unknown", detail, group_id)

    def _landed(self, run_id: str, task: asyncio.Task) -> None:
        if self._in_flight.get(run_id) is task:
            del self._in_flight[run_id]
        if not task.cancelled():
            task.exception()  # Otherwise asyncio logs it, with the file's address.

    async def _settle(self, run_id: str, records: list[EditRecord]) -> list[EditRecord]:
        """Compare the sheet with what was being written, and save the outcome."""
        task = self._in_flight.get(run_id)
        if records and task:
            await asyncio.wait({task}, timeout=self._limits.google_call)
        landed = task is None or task.done()
        groups: dict[str, list[EditRecord]] = {}
        for record in records:
            groups.setdefault(record.group_id, []).append(record)
        for group in groups.values():
            try:
                await self._judge(group, landed)
            except Exception:
                for record in group:
                    record.status = "unknown"
            # The originals come first: once the undo is settled, nothing looks at them again.
            if group[0].id.startswith(UNDO):
                await self._update_originals(group)
            await self._save(group)
        return records

    async def _judge(self, group: list[EditRecord], landed: bool) -> None:
        file_id, title = group[0].file_id, group[0].tab
        _, tabs = await self._open(file_id)
        if not group[0].cell:
            found = any(t.title == title for t in tabs)
            group[0].status = "applied" if found else "failed" if landed else "unknown"
            return
        cells = [r.cell for r in group] + [r.row.cell for r in group if r.row]
        now = await self._look(file_id, _find_tab(tabs, title), cells)
        for record in group:
            cell = now[record.cell]
            if record.row and _moved([record.row], now):
                record.status = "unknown"
            elif cell.holds(record.new_input):
                record.status = "undone" if record.id.startswith(UNDO) else "applied"
                record.new_raw = cell.raw
            elif cell.raw == record.old_raw and landed:
                record.status = "failed"
            else:
                record.status = "unknown"

    async def _update_originals(self, undo: list[EditRecord]) -> None:
        """An undo that wasn't confirmed can be tried again, unless it turns out to have worked."""
        statuses = {
            r.id.removeprefix(UNDO): "undone" if r.status == "undone" else "applied" for r in undo
        }
        run_id = undo[0].group_id.removeprefix(UNDO).partition(":")[2]
        originals = await self._store.edits_for_run(run_id)
        await self._save(
            replace(e, status=statuses[e.id])
            for e in originals
            if e.id in statuses and e.status != statuses[e.id]
        )

    async def _save(self, records: Iterable[EditRecord]) -> None:
        await asyncio.gather(*(self._store.save_edit(r) for r in records))

    async def _grow(self, file_id: str, tab: _Tab, positions: list[Position]) -> _Tab:
        """Add rows or columns, because Google refuses to write outside the grid."""
        rows = max(r for r, _ in positions) - tab.rows
        columns = max(c for _, c in positions) - tab.columns
        requests = [
            {"appendDimension": {"sheetId": tab.id, "dimension": dimension, "length": length}}
            for dimension, length in (("ROWS", rows), ("COLUMNS", columns))
            if length > 0
        ]
        if requests:
            await self._call(
                self._service.spreadsheets().batchUpdate(
                    spreadsheetId=file_id, body={"requests": requests}
                )
            )
        return replace(tab, rows=tab.rows + max(rows, 0), columns=tab.columns + max(columns, 0))

    # Google calls

    async def _call(self, request: Any) -> Any:
        return await call_google(request, self._limits.google_call)

    async def _open(self, file_id: str) -> tuple[DriveFile, list[_Tab]]:
        file = await self._folder.require(file_id)
        if file.mime_type != SHEET_TYPE:
            raise SheetError(f"{file.name} is not a Google Sheet.")
        request = self._service.spreadsheets().get(spreadsheetId=file_id, fields=TAB_FIELDS)
        tabs = []
        for sheet in (await self._call(request))["sheets"]:
            properties = sheet["properties"]
            # Tabs that hold only a chart have no grid.
            if grid := properties.get("gridProperties"):
                size = grid["rowCount"], grid["columnCount"]
                merges = sheet.get("merges", [])
                tabs.append(_Tab(properties["title"], properties.get("sheetId", 0), *size, merges))
        if not tabs:
            raise SheetError(f"{file.name} has no tabs with cells.")
        return file, tabs

    async def _look(
        self, file_id: str, tab: _Tab, cells: list[str], rows: Iterable[int] = ()
    ) -> dict[str, _Cell]:
        """These cells, and any others that aren't empty in these rows."""
        ranges = [c for c in cells if tab.contains(_position(c))]
        width = min(tab.columns, MAX_COLUMNS)
        ranges += [_span((row, 1), (row, width)) for row in rows if row <= tab.rows]
        if not ranges:
            return {c: _Cell() for c in cells}
        shown, raw = await asyncio.gather(
            self._fetch(file_id, tab.title, ranges, "FORMATTED_VALUE"),
            self._fetch(file_id, tab.title, ranges, "FORMULA"),
        )
        return {
            _name(p): _Cell(str(shown.get(p, "")), _to_raw(raw.get(p, "")))
            for p in {_position(c) for c in cells} | shown.keys()
        }

    async def _look_again(
        self, file_id: str, tab: _Tab, cells: list[str]
    ) -> dict[str, _Cell] | None:
        """The cells after a write. None if they can't be read, since the write still counts."""
        try:
            return await self._look(file_id, tab, cells)
        except Exception as error:
            logger.warning("A saved change was not read back: %s", type(error).__name__)
            return None

    async def _fetch(
        self, file_id: str, tab: str, ranges: list[str], render: str
    ) -> dict[Position, Any]:
        request = (
            self._service.spreadsheets()
            .values()
            .batchGet(
                spreadsheetId=file_id,
                ranges=[_quoted(tab, r) for r in ranges],
                valueRenderOption=render,
                dateTimeRenderOption="SERIAL_NUMBER",
            )
        )
        found = {}
        answer = await self._call(request)
        for cell_range, part in zip(ranges, answer["valueRanges"], strict=True):
            top, left = _position(cell_range.partition(":")[0])
            for r, row in enumerate(part.get("values", []), top):
                for c, value in enumerate(row, left):
                    found[r, c] = value
        return found


# Rows


def _label(row: int, now: dict[str, _Cell], edited: list[str]) -> RowLabel | None:
    """The row's first cell that identifies it: not edited, a formula, true or false."""
    for column in range(1, MAX_COLUMNS + 1):
        name = _name((row, column))
        cell = now.get(name, _Cell())
        usable = not _is_formula(cell.raw) and cell.raw not in ("true", "false")
        if cell.shown.strip() and usable and name not in edited:
            return RowLabel(name, cell.shown)
    return None


def _moved(labels: list[RowLabel], now: dict[str, _Cell]) -> str:
    """Which rows aren't where they were, or nothing."""
    found = {r.cell: (now.get(r.cell, _Cell()).shown, r.text) for r in labels}
    different = [
        f'{cell} now holds "{_short(text)}", not "{_short(before)}"'
        for cell, (text, before) in found.items()
        if text.strip() != before.strip()
    ]
    return f"The rows seem to have moved: {'; '.join(different)}." if different else ""


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= 50 else text[:50] + "..."


# Reports

UNREAD = " I couldn't read it back to check how it looks."


def _describe_saved(
    changes: list[CellChange], before: dict[str, _Cell], after: dict[str, _Cell] | None
) -> tuple[str, str]:
    """Each change with the text the sheet shows, and notes on what it shows differently."""
    lines, different = [], []
    for c in changes:
        new = c.new
        if after and not _is_formula(c.new):
            cell = after[c.cell]
            new = cell.shown
            # A date may be shown in the sheet's own format, but not as a plain number.
            is_date = cell.raw == _day_number(c.new) and cell.shown != cell.raw
            if not cell.shows(c.new) and not is_date:
                different.append(f'{c.cell} now shows "{cell.shown}", not "{c.new}".')
        lines.append(f'{c.cell}: "{before[c.cell].shown}" -> "{new}"')
    notes = UNREAD if after is None else "".join(f" {text}" for text in different)
    return f"{'; '.join(lines)}.", notes


def _wrong_formats(edits: list[EditRecord], after: dict[str, _Cell] | None) -> str:
    """Undo restores values but not formats, so a number can still show as a date."""
    if after is None:
        return UNREAD
    different = [
        f'{e.cell} now shows "{after[e.cell].shown}", not "{e.old_shown}"'
        for e in edits
        # A formula's result can change by itself.
        if e.old_shown is not None
        and not _is_formula(e.old_raw)
        and after[e.cell].shown.strip() != e.old_shown.strip()
    ]
    if not different:
        return ""
    return (
        f" {'; '.join(different)}. The value is restored, but the cell's format needs correcting."
    )


def describe_edits(edits: list[EditRecord]) -> str:
    """What happened to each cell, such as "Saved: Plants, Sheet1: D4, D5"."""
    undos = [e for e in edits if e.id.startswith(UNDO)]
    changes = [e for e in edits if not e.id.startswith(UNDO)]
    saved = [e for e in changes if e.status == "applied"]
    # A failed cell may have been saved by a second try.
    done = {(e.file_id, e.tab, e.cell) for e in saved}
    failed = [e for e in changes if e.status == "failed"]
    groups = {
        "Saved": saved,
        "Undone": [e for e in undos if e.status == "undone"],
        "Not saved": [e for e in failed if (e.file_id, e.tab, e.cell) not in done],
        "Not undone": [e for e in undos if e.status == "failed"],
        "Not confirmed, please check": [e for e in edits if e.status == "unknown"],
    }
    return "\n".join(f"{label}: {_places(found)}" for label, found in groups.items() if found)


def describe_briefly(edits: list[EditRecord]) -> str:
    """Such as "Saved in Plants: Calathea.", or every cell if anything needs the user's attention.

    More than three rows, or any without a name, are only counted.
    """
    if any(e.status != "applied" or e.id.startswith(UNDO) or not e.cell for e in edits):
        return describe_edits(edits)
    files: dict[str, list[EditRecord]] = {}
    for e in edits:
        files.setdefault(e.file_id, []).append(e)
    return "\n".join(f"Saved in {f[0].file_name}: {_name_rows(f)}." for f in files.values())


def _name_rows(edits: list[EditRecord]) -> str:
    # With the label, because rows can move between two edits. Each row is listed once, in order.
    rows = dict.fromkeys((e.tab, _position(e.cell)[0], _row_name(e.row)) for e in edits)
    names = [name for _, _, name in rows]
    if len(names) <= 3 and all(names):
        return ", ".join(names)
    return "1 row" if len(names) == 1 else f"{len(names)} rows"


def _row_name(label: RowLabel | None) -> str:
    """Empty unless it looks like a name: text in the first column that isn't just a date."""
    if label is None or _position(label.cell)[1] != 1 or not any(map(str.isalpha, label.text)):
        return ""
    return _short(label.text)


def _places(edits: list[EditRecord]) -> str:
    """For example "Plants, Sheet1: D4, D5". A new tab has no cells."""
    cells: dict[tuple[str, str], list[str]] = {}
    for e in edits:
        cells.setdefault((e.file_name, e.tab), []).append(e.cell or "new tab")
    return "; ".join(f"{file}, {tab}: {', '.join(found)}" for (file, tab), found in cells.items())


# Cell names


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _name(position: Position) -> str:
    row, column = position
    letters = ""
    while column:
        column, rest = divmod(column - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return f"{letters}{row}"


def _position(cell: str) -> Position:
    match = CELL.fullmatch(cell)
    if not match:
        raise SheetError(f'"{cell}" is not a cell name such as D5.')
    return int(match[2]), _column_number(match[1])


def _clip(cell_range: str, tab: _Tab) -> tuple[Position, Position]:
    """The corners of a range such as D5, A3:H12, E4:E or 3:12, kept inside the tab."""
    first, colon, last = cell_range.partition(":")
    start = RANGE_PART.fullmatch(first)
    end = RANGE_PART.fullmatch(last if colon else first)
    if not first or (colon and not last) or not start or not end:
        raise SheetError(f'"{cell_range}" is not a range such as A3:H12.')
    top, left = int(start[2] or 1), _column_number(start[1] or "A")
    if (end[2] and int(end[2]) < top) or (end[1] and _column_number(end[1]) < left):
        raise SheetError(f'"{cell_range}" ends before it starts.')
    bottom = min(int(end[2] or tab.rows), tab.rows)
    right = min(_column_number(end[1]) if end[1] else tab.columns, tab.columns)
    return (top, left), (bottom, right)


def _span(first: Position, last: Position) -> str:
    return f"{_name(first)}:{_name(last)}"


def _quoted(tab: str, cells: str) -> str:
    return "'" + tab.replace("'", "''") + "'!" + cells


def _find_tab(tabs: list[_Tab], title: str) -> _Tab:
    for tab in tabs:
        if tab.title == title:
            return tab
    names = ", ".join(t.title for t in tabs)
    raise SheetError(f"There is no tab named {title}. The tabs are: {names}.")


def _rows(shown: dict[Position, Any], formulas: dict[Position, Any]) -> tuple[list[dict], bool]:
    """The rows for Claude, and whether some were left out for being too long."""
    rows: dict[int, dict] = {}
    # Google can leave cells filled by another cell's formula out of `formulas`.
    for position in sorted(shown.keys() | formulas.keys()):
        value = str(shown.get(position, ""))
        raw = str(formulas.get(position, ""))
        formula = raw.startswith("=") or (_Cell(value, raw).is_filled() and "in another cell")
        if value or formula:
            cell = {"value": value} | ({"formula": formula} if formula else {})
            rows.setdefault(position[0], {})[_name(position)] = cell
    kept: list[dict] = []
    size = 0
    for row in rows.values():
        size += len(json.dumps(row, ensure_ascii=False))
        if size > MAX_READ_CHARACTERS:
            return kept, True
        kept.append(row)
    return kept, False


# Raw values


def _is_formula(text: str) -> bool:
    # Sheets also turns a typed "+A1" into a formula.
    return text.lstrip().startswith(("=", "+"))


def _day_number(text: str) -> str | None:
    """How Sheets stores a typed date such as 2026-12-25, or None for other text."""
    if not ISO_DATE.fullmatch(text.strip()):
        return None
    try:
        return str((date.fromisoformat(text.strip()) - DAY_ZERO).days)
    except ValueError:
        return None


def _typed(text: str) -> Any:
    """The number or true/false that the text spells in JSON, or the text itself."""
    try:
        value = json.loads(text)
    except ValueError, RecursionError:
        return text
    return value if isinstance(value, int | float) else text


def _to_raw(value: Any) -> str:
    """Text that restores a cell from Google's FORMULA view exactly.

    Numbers and true/false become JSON. Text that looks like one gets the leading
    apostrophe that Sheets itself uses to mark text.
    """
    if not isinstance(value, str):
        return json.dumps(value)
    looks_typed = not isinstance(_typed(value), str)
    return "'" + value if looks_typed or value.startswith(("'", "+")) else value


def _from_raw(raw: str) -> Any:
    """The value to send so that Sheets doesn't read the text as a date or a local number."""
    value = _typed(raw)
    if not isinstance(value, str) or raw == "" or raw.startswith(("=", "'")):
        return value
    return "'" + raw
