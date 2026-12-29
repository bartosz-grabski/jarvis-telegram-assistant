"""The tools Claude can use. Each one is defined once, here, and labelled read or write."""

import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, time, timedelta
from typing import Annotated, Any, Literal, get_args
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from assistant.config import Limits, Owner
from assistant.creator import Creator
from assistant.drive import Folder, NotInFolder
from assistant.help import help_text
from assistant.models import CellChange, PendingFile, Prompt, Repeat, Schedule, SheetCheck
from assistant.reader import Reader, ReadError
from assistant.schedules import next_time
from assistant.sheets import EditResult, SheetError, Sheets
from assistant.store import Store
from assistant.telegram import Button, Telegram

logger = logging.getLogger(__name__)

Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAYS: tuple[Weekday, ...] = get_args(Weekday)

# How a run's recorded actions start if they only sent the user a message.
ASKED, FOR_APPROVAL, PROPOSED = "Asked: ", "Sent for approval: ", "Proposed a new sheet: "
ONLY_SENT = (ASKED, FOR_APPROVAL, PROPOSED)

type Access = Literal["read", "write"]
type Handler = Callable[[Any, ToolContext], Awaitable[ToolOutcome]]


class ToolError(Exception):
    """The request can't be carried out. The message is written for Claude."""


@dataclass(frozen=True)
class ToolContext:
    run_id: str
    sheets: Sheets
    folder: Folder
    store: Store
    telegram: Telegram
    creator: Creator
    clock: Callable[[], datetime]
    limits: Limits = Limits()
    request: str = ""  # the user's message
    reader: Reader | None = None
    owner: Owner = field(kw_only=True)

    def buttons_expire(self) -> datetime:
        return self.clock() + timedelta(hours=self.limits.approval_hours)


@dataclass(frozen=True)
class ToolOutcome:
    """`ends_turn` means the run is over and waits for the user."""

    content: str
    is_error: bool = False
    ends_turn: bool = False


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[Input]
    access: Access
    handler: Handler


class Registry:
    def __init__(self, tools: Iterable[Tool]) -> None:
        self._tools = {t.name: t for t in sorted(tools, key=lambda t: t.name)}

    def schemas(self) -> list[dict]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_model.model_json_schema(),
            }
            for t in self._tools.values()
        ]

    def access(self, name: str) -> Access:
        """An unknown tool counts as a write, the more careful choice."""
        return self._tools[name].access if name in self._tools else "write"

    async def call(self, name: str, raw_input: dict, ctx: ToolContext) -> ToolOutcome:
        tool = self._tools.get(name)
        if tool is None:
            return ToolOutcome(f"There is no tool named {name}.", is_error=True)
        try:
            args = tool.input_model.model_validate(raw_input)
        except ValidationError as error:
            return ToolOutcome(f"Invalid input. {_problems(error)}", is_error=True)
        try:
            return await tool.handler(args, ctx)
        except (ToolError, SheetError, ReadError, NotInFolder) as error:
            return ToolOutcome(str(error), is_error=True)
        except Exception as error:
            # Only the type: the message could quote file contents.
            logger.warning("Run %s: %s failed: %s", ctx.run_id, name, type(error).__name__)
            content = "The tool failed unexpectedly."
            if tool.access == "write":
                content += (
                    " The change may still have been saved. Don't repeat it before you have "
                    "checked, for example with read_sheet or list_schedules."
                )
            return ToolOutcome(content, is_error=True)


def _problems(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in error.errors()
    )


async def _record(ctx: ToolContext, text: str) -> None:
    """Note what was done, in case the run ends without an answer. The work itself is done."""
    try:
        await ctx.store.record_action(ctx.run_id, text)
    except Exception as error:
        logger.warning("Action of %s was not recorded: %s", ctx.run_id, type(error).__name__)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# Inputs


def _real_date(value: str) -> str:
    datetime.fromisoformat(value)  # Raises ValueError for a date such as 30 February.
    return value


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
FileId = Annotated[str, Field(description="The file's id from list_files.")]
Column = Annotated[str, Field(pattern="^[A-Z]{1,3}$", description="A column letter.")]
# Without an offset, so that a wrong one can't move the time.
LocalTime = Annotated[
    str,
    Field(
        pattern=r"^\d{4}-\d{2}-\d{2}T([01]\d|2[0-3]):[0-5]\d$",
        description="Next run in the owner's local time, as YYYY-MM-DDTHH:MM. With repeat, it "
        "moves only that one run.",
    ),
    AfterValidator(_real_date),
]


class NoInput(Input):
    pass


class Undo(Input):
    skip: str | None = Field(
        None,
        description="The change ID from an earlier conflict. Only if the user agreed to leave that "
        "change as it is and undo the one before it.",
    )


class ReadSheet(Input):
    file_id: FileId
    tab: str | None = Field(None, description="The first tab if left out.")
    cell_range: str | None = Field(None, description="For example A3:H12. All if left out.")


class ReadFormulas(Input):
    file_id: FileId
    tab: str
    cells: list[str] = Field(min_length=1, max_length=20, description="For example E5.")


class ReadFile(Input):
    question: Words = Field(
        description="Everything you need from the file, in full. The reader sees only this and the "
        "file, not the conversation."
    )
    file_id: str | None = Field(None, description="For a file in the folder: id from list_files.")
    attachment_id: str | None = Field(
        None, description="For a file they sent in the chat: attachment_id from the context block."
    )

    @model_validator(mode="after")
    def _one_source(self) -> ReadFile:
        if (self.file_id is None) == (self.attachment_id is None):
            raise ValueError("give either file_id or attachment_id")
        return self


class ChangeInput(Input):
    cell: str = Field(description="For example D5.")
    expected: str = Field(description="The value read_sheet showed, or empty for an empty cell.")
    new: str = Field(description="The new value. Empty clears the cell.")


class ChangeCells(Input):
    file_id: FileId
    tab: str
    changes: list[ChangeInput] = Field(min_length=1)


class AppendRow(Input):
    file_id: FileId
    tab: str
    values: list[str] = Field(min_length=1, description="From column A. Empty skips a column.")


class AddTab(Input):
    file_id: FileId
    title: Name
    headers: list[Name] = Field(min_length=1)


class CreateSheetFile(Input):
    name: Name
    headers: list[Name] = Field(min_length=1)


class AskChoice(Input):
    question: Words
    options: list[Name] = Field(min_length=2, max_length=8, description="Short button labels.")


class Remember(Input):
    key: Name = Field(description="A short name. Saving it again replaces the fact.")
    value: Words


class Forget(Input):
    key: Name


class RepeatInput(Input):
    every: Literal["day", "week", "month"]
    at: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="Local time, HH:MM.")
    weekdays: list[Weekday] | None = Field(
        None, min_length=1, description="Only for week, and required there."
    )
    day: int | None = Field(
        None,
        ge=1,
        le=31,
        description="Only for month, and required there. Shorter months use their last day.",
    )

    @model_validator(mode="after")
    def _fits(self) -> RepeatInput:
        if (self.every == "week") != (self.weekdays is not None):
            raise ValueError("weekdays must be given for every=week, and only then")
        if (self.every == "month") != (self.day is not None):
            raise ValueError("day must be given for every=month, and only then")
        return self

    def to_repeat(self) -> Repeat:
        weekdays = sorted({WEEKDAYS.index(d) for d in self.weekdays or []})
        return Repeat(self.every, time.fromisoformat(self.at), weekdays, self.day)


class Timing(Input):
    next_at: LocalTime | None = None
    repeat: RepeatInput | None = None


class CreateReminder(Timing):
    title: Name
    text: Words = Field(description="The message to send.")


class CreateSheetCheck(Timing):
    title: Name
    label: Name = Field(description="What is due, in the user's language, such as Watering.")
    file_id: FileId
    tab: str
    header_row: int = Field(ge=1, description="Rows below this one are checked.")
    name_col: Column = Field(description="The column that names each row.")
    due_col: Column = Field(description="The column with the next due date.")
    done_col: Column = Field(
        description="The column where Done writes the date. It must hold typed dates, not formulas."
    )


class ChangeSchedule(Timing):
    id: str
    title: Name | None = None
    text: Words | None = Field(None, description="Only for reminders.")


class CancelSchedule(Input):
    id: str


# Files


async def _list_files(args: NoInput, ctx: ToolContext) -> ToolOutcome:
    files = await ctx.folder.files()
    return ToolOutcome(
        _json(
            [
                {"id": f.id, "path": f.path, "type": f.mime_type, "modified": f.modified}
                for f in files
            ]
        )
    )


async def _read_sheet(args: ReadSheet, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome(_json(await ctx.sheets.read(args.file_id, args.tab, args.cell_range)))


async def _read_formulas(args: ReadFormulas, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome(_json(await ctx.sheets.formulas(args.file_id, args.tab, args.cells)))


async def _read_file(args: ReadFile, ctx: ToolContext) -> ToolOutcome:
    if ctx.reader is None:
        raise ToolError("Reading files is not set up.")
    if args.file_id is not None:
        found = await ctx.reader.ask_file(ctx.run_id, args.file_id, args.question)
    else:
        found = await ctx.reader.ask_attachment(ctx.run_id, args.attachment_id, args.question)
    return ToolOutcome(_json(asdict(found)))


async def _change_cells(args: ChangeCells, ctx: ToolContext) -> ToolOutcome:
    changes = [CellChange(c.cell, c.expected, c.new) for c in args.changes]
    result = await ctx.sheets.change(ctx.run_id, args.file_id, args.tab, changes)
    if result.status == "needs_approval":
        lines = [_change_line(c, result.formulas.get(c.cell)) for c in changes]
        await _ask_approval(ctx, result, args.file_id, args.tab, lines)
    return _edit_outcome(result)


def _change_line(change: CellChange, formula: str | None) -> str:
    if formula is None:
        return f'{change.cell}: "{change.expected}" -> "{change.new}"'
    kind = "formula" if change.new.lstrip().startswith(("=", "+")) else "value"
    new = change.new or "(empty)"
    return (
        f'{change.cell}, now showing "{change.expected}"\nOld formula: {formula}\nNew {kind}: {new}'
    )


async def _append_row(args: AppendRow, ctx: ToolContext) -> ToolOutcome:
    result = await ctx.sheets.append_row(ctx.run_id, args.file_id, args.tab, args.values)
    if result.status == "needs_approval":
        row = "New row: " + " | ".join(f'"{v}"' for v in args.values)
        await _ask_approval(ctx, result, args.file_id, args.tab, [row])
    return _edit_outcome(result)


async def _add_tab(args: AddTab, ctx: ToolContext) -> ToolOutcome:
    return _edit_outcome(
        await ctx.sheets.add_tab(ctx.run_id, args.file_id, args.title, args.headers)
    )


async def _undo(args: Undo, ctx: ToolContext) -> ToolOutcome:
    result = await ctx.sheets.undo(ctx.run_id, args.skip)
    outcome = _edit_outcome(result)
    if result.status == "conflict" and result.group_id:
        return replace(outcome, content=f"{outcome.content} Change ID: {result.group_id}")
    return outcome


async def _ask_approval(
    ctx: ToolContext, result: EditResult, file_id: str, tab: str, lines: list[str]
) -> None:
    file = await ctx.folder.require(file_id)
    text = "\n".join([f"{file.path}, {tab}", *lines, "", result.detail])
    approve = Button("Approve", f"approve:{result.pending_id}")
    cancel = Button("Cancel", f"cancel:{result.pending_id}")
    await ctx.telegram.send(text, [[approve, cancel]])
    await _record(ctx, f"{FOR_APPROVAL}{file.path}, {tab}.")


def _edit_outcome(result: EditResult) -> ToolOutcome:
    content = f"{result.status}: {result.detail}"
    if result.status == "needs_approval":
        content += " The user now has the exact change with Approve and Cancel buttons."
    return ToolOutcome(content, is_error=result.status not in ("applied", "needs_approval"))


async def _create_sheet_file(args: CreateSheetFile, ctx: ToolContext) -> ToolOutcome:
    request = PendingFile(uuid4().hex, args.name, args.headers, ctx.buttons_expire())
    await ctx.store.save_file_request(request)
    text = f"Create a new sheet?\nName: {args.name}\nColumns: {', '.join(args.headers)}"
    create = Button("Create", f"create:{request.id}")
    change = Button("Change", f"change:{request.id}")
    await ctx.telegram.send(text, [[create, change]])
    await _record(ctx, f"{PROPOSED}{args.name}.")
    return ToolOutcome(
        "Not created yet. The user now has the name and columns with Create and Change buttons."
    )


# Questions and facts


async def _ask_choice(args: AskChoice, ctx: ToolContext) -> ToolOutcome:
    prompt = Prompt(
        uuid4().hex,
        args.options,
        ctx.buttons_expire(),
        question=args.question,
        request=ctx.request,
    )
    await ctx.store.save_prompt(prompt)
    buttons = [[Button(o, f"choice:{prompt.id}:{n}")] for n, o in enumerate(args.options)]
    await ctx.telegram.send(args.question, buttons)
    await _record(ctx, f"{ASKED}{args.question}")
    return ToolOutcome("Asked. The answer will be the user's next message.", ends_turn=True)


async def _remember(args: Remember, ctx: ToolContext) -> ToolOutcome:
    await ctx.store.set_fact(args.key, args.value)
    return await _done(ctx, f"Saved the fact {args.key}.")


async def _forget(args: Forget, ctx: ToolContext) -> ToolOutcome:
    facts = await ctx.store.facts()
    if args.key not in facts:
        raise ToolError(f"There is no such fact. The saved ones are: {', '.join(facts) or 'none'}.")
    await ctx.store.delete_fact(args.key)
    return await _done(ctx, f"Removed the fact {args.key}.")


async def _read_help(args: NoInput, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome(help_text(ctx.limits, ctx.owner))


async def _done(ctx: ToolContext, text: str) -> ToolOutcome:
    await _record(ctx, text)
    return ToolOutcome(text)


# Schedules

GONE = "There is no schedule with that id. Use list_schedules."


async def _create_reminder(args: CreateReminder, ctx: ToolContext) -> ToolOutcome:
    schedule = Schedule(
        id=uuid4().hex,
        title=args.title,
        kind="reminder",
        next_at=_first_run(args, ctx),
        repeat=args.repeat.to_repeat() if args.repeat else None,
        text=args.text,
    )
    return await _save_schedule(schedule, ctx)


async def _create_sheet_check(args: CreateSheetCheck, ctx: ToolContext) -> ToolOutcome:
    next_at = _first_run(args, ctx)
    await _check_columns(args, ctx)
    check = SheetCheck(
        file_id=args.file_id,
        tab=args.tab,
        header_row=args.header_row,
        name_col=args.name_col,
        due_col=args.due_col,
        done_col=args.done_col,
        label=args.label,
    )
    schedule = Schedule(
        id=uuid4().hex,
        title=args.title,
        kind="sheet_check",
        next_at=next_at,
        repeat=args.repeat.to_repeat() if args.repeat else None,
        check=check,
    )
    return await _save_schedule(schedule, ctx)


async def _check_columns(args: CreateSheetCheck, ctx: ToolContext) -> None:
    """Refuse columns that could never work, since the check would then just stay silent."""

    def below_header(column: str) -> str:
        return f"{column}{args.header_row + 1}:{column}"

    due = await ctx.sheets.cells(args.file_id, args.tab, [below_header(args.due_col)])
    if not any(type(c.raw) in (int, float) for c in due.values()):
        raise ToolError(f"Column {args.due_col} has no dates below row {args.header_row}.")
    done = await ctx.sheets.read(args.file_id, args.tab, below_header(args.done_col))
    if any(cell.get("formula") for row in done["rows"] for cell in row.values()):
        raise ToolError(f"Column {args.done_col} holds formulas, so Done can't write there.")


async def _list_schedules(args: NoInput, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome(
        _json([_describe(s, ctx.owner.time_zone) for s in await ctx.store.schedules()])
    )


async def _change_schedule(args: ChangeSchedule, ctx: ToolContext) -> ToolOutcome:
    schedule = await _find_schedule(args.id, ctx)
    if not args.model_dump(exclude={"id"}, exclude_none=True):
        raise ToolError("Nothing to change was given.")
    if args.text and schedule.kind != "reminder":
        raise ToolError("Only a reminder has a text.")
    changes: dict[str, Any] = {}
    if args.title:
        changes["title"] = args.title
    if args.text:
        changes["text"] = args.text
    if args.next_at or args.repeat:
        changes["next_at"] = _first_run(args, ctx)
    if args.repeat:
        changes["repeat"] = args.repeat.to_repeat()
    # Only these fields, because /tick may be moving the schedule at the same time.
    changed = await ctx.store.update_schedule(schedule.id, **changes)
    if changed is None:
        raise ToolError(GONE)
    return await _saved(changed, "Changed", ctx)


async def _cancel_schedule(args: CancelSchedule, ctx: ToolContext) -> ToolOutcome:
    schedule = await _find_schedule(args.id, ctx)
    if not await ctx.store.delete_schedule(schedule.id):
        raise ToolError(GONE)
    return await _done(ctx, f"Cancelled {schedule.title}.")


async def _find_schedule(id: str, ctx: ToolContext) -> Schedule:
    for schedule in await ctx.store.schedules():
        if schedule.id == id:
            return schedule
    raise ToolError(GONE)


async def _save_schedule(schedule: Schedule, ctx: ToolContext) -> ToolOutcome:
    await ctx.store.save_schedule(schedule)
    return await _saved(schedule, "Saved", ctx)


async def _saved(schedule: Schedule, verb: str, ctx: ToolContext) -> ToolOutcome:
    kind = "reminder" if schedule.kind == "reminder" else "sheet check"
    zone = ctx.owner.time_zone
    next_at = _local(schedule.next_at, zone)
    await _record(ctx, f"{verb} the {kind} {schedule.title}, next at {next_at}.")
    return ToolOutcome(f"Saved. {_json(_describe(schedule, zone))}")


def _first_run(timing: Timing, ctx: ToolContext) -> datetime:
    now, zone = ctx.clock(), ctx.owner.time_zone
    if timing.next_at:
        next_at = datetime.fromisoformat(timing.next_at).replace(tzinfo=zone)
        if next_at <= now:
            raise ToolError(f"next_at is in the past. It is now {_local(now, zone)}, {zone} time.")
        return next_at
    if timing.repeat:
        return next_time(timing.repeat.to_repeat(), now, zone)
    raise ToolError("Give next_at, repeat or both.")


def _local(moment: datetime, zone: ZoneInfo) -> str:
    return f"{moment.astimezone(zone):%Y-%m-%d %H:%M}"


def _describe(schedule: Schedule, zone: ZoneInfo) -> dict:
    described: dict[str, Any] = {
        "id": schedule.id,
        "title": schedule.title,
        "kind": schedule.kind,
        "next_at": _local(schedule.next_at, zone),
    }
    if repeat := schedule.repeat:
        described["repeat"] = {"every": repeat.every, "at": f"{repeat.at:%H:%M}"}
        if repeat.weekdays:
            described["repeat"]["weekdays"] = [WEEKDAYS[d] for d in repeat.weekdays]
        if repeat.day:
            described["repeat"]["day"] = repeat.day
    if schedule.text:
        described["text"] = schedule.text
    if schedule.check:
        described["check"] = vars(schedule.check)
    return described


def build_registry() -> Registry:
    return Registry(
        [
            Tool(
                "list_files",
                "List every file in the shared folder and its subfolders. Use it to find the "
                "right file.",
                NoInput,
                "read",
                _list_files,
            ),
            Tool(
                "read_sheet",
                "Read a Google Sheet: its tab names, and one tab's cells as shown. Formula cells "
                "are marked, also those filled by a formula in another cell. If truncated is true, "
                "ask for a smaller range. For other files, use read_file.",
                ReadSheet,
                "read",
                _read_sheet,
            ),
            Tool(
                "read_formulas",
                "Read the full formulas in up to 20 cells that read_sheet marked. A cell without "
                "one gives null. Formulas can be long, so ask only for the cells you need: to "
                "explain or check a calculated value, or before changing or copying a formula.",
                ReadFormulas,
                "read",
                _read_formulas,
            ),
            Tool(
                "read_file",
                "Ask a question about one file, from the folder or sent in the chat: a PDF, "
                "picture, text, Google Doc or Slides, or Word, Excel or PowerPoint file. Each "
                "call reads the whole file again and costs more than other tools, so ask for "
                "everything you need at once.",
                ReadFile,
                "read",
                _read_file,
            ),
            Tool(
                "read_help",
                "Read how you and the app around you work: abilities, buttons, reminders, undo, "
                "limits, chats, costs and alerts.",
                NoInput,
                "read",
                _read_help,
            ),
            Tool(
                "change_cells",
                "Change cells in one tab, all or none. Read them first. Write dates as "
                "YYYY-MM-DD, and decimals as your instructions say. Only an applied result "
                "means it was saved. It says what the sheet now shows, so correct a value that was "
                "read wrongly. Changes involving formulas are sent to the user for approval. "
                "Before you replace a formula, read it with read_formulas.",
                ChangeCells,
                "write",
                _change_cells,
            ),
            Tool(
                "append_row",
                "Add a row below the last filled row of a tab. Read the headers first. Values "
                "follow the same rules as change_cells.",
                AppendRow,
                "write",
                _append_row,
            ),
            Tool(
                "add_tab",
                "Add a tab with headers in row 1 to an existing Google Sheet. Undo can't remove "
                "it.",
                AddTab,
                "write",
                _add_tab,
            ),
            Tool(
                "undo_last_change",
                "Undo the latest saved change that hasn't been undone. Each call undoes one more. "
                "Added tabs are skipped and stay. After a conflict, tell the user, and don't call "
                "it again without asking, because it could undo an older change.",
                Undo,
                "write",
                _undo,
            ),
            Tool(
                "create_sheet_file",
                "Propose a new Google Sheet in the shared folder. The user gets Create and Change "
                "buttons, and it is created only if they tap Create. Check list_files first for "
                "an existing one.",
                CreateSheetFile,
                "write",
                _create_sheet_file,
            ),
            Tool(
                "ask_choice",
                "Ask the user one question with 2 to 8 buttons, and end your turn. Call it last "
                "and alone.",
                AskChoice,
                "write",
                _ask_choice,
            ),
            Tool(
                "remember",
                "Save a fact for later conversations, such as which file holds the plants.",
                Remember,
                "write",
                _remember,
            ),
            Tool("forget", "Remove a saved fact.", Forget, "write", _forget),
            Tool(
                "create_reminder",
                "Schedule a message to the user. Give next_at for one time, repeat for a "
                "recurring one, or both to set when a recurring one starts.",
                CreateReminder,
                "write",
                _create_reminder,
            ),
            Tool(
                "create_sheet_check",
                "Schedule a check of a due-date column. It messages the user only when rows are "
                "due, and its Done button writes that day's date for them. Read the sheet first "
                "to find the columns. Usually give repeat.",
                CreateSheetCheck,
                "write",
                _create_sheet_check,
            ),
            Tool(
                "list_schedules",
                "List all reminders and sheet checks, with their ids and next runs.",
                NoInput,
                "read",
                _list_schedules,
            ),
            Tool(
                "change_schedule",
                "Change a schedule's title, text or time. Fields left out stay as they are. To "
                "change a check's columns, or to stop repeating, cancel it and create a new one.",
                ChangeSchedule,
                "write",
                _change_schedule,
            ),
            Tool(
                "cancel_schedule",
                "Cancel a reminder or sheet check for good.",
                CancelSchedule,
                "write",
                _cancel_schedule,
            ),
        ]
    )
