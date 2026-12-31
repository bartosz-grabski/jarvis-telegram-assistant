"""What every tool is made of. The tools are in tools.py and event_tools.py."""

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict

from assistant.calendars import Calendars
from assistant.config import Limits, Owner
from assistant.creator import Creator
from assistant.drive import Folder
from assistant.reader import Reader
from assistant.sheets import Sheets
from assistant.store import Store
from assistant.telegram import Telegram

logger = logging.getLogger(__name__)

# How a run's recorded action starts if it only sent the user something to approve.
FOR_APPROVAL = "Sent for approval: "

Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAYS: tuple[Weekday, ...] = get_args(Weekday)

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
    calendars: Calendars | None = field(default=None, kw_only=True)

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


async def _record(ctx: ToolContext, text: str) -> None:
    """Note what was done, in case the run ends without an answer. The work itself is done."""
    try:
        await ctx.store.record_action(ctx.run_id, text)
    except Exception as error:
        logger.warning("Action of %s was not recorded: %s", ctx.run_id, type(error).__name__)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
