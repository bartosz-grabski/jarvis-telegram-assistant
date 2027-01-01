"""Runs one request within the time limits, and always tells the user how it ended."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from anthropic import AsyncAnthropic

from assistant.agent import AgentError, AgentResult, run_agent
from assistant.config import Limits
from assistant.logs import describe_error
from assistant.models import Reply, RunStatus
from assistant.prompt import prompt_version, user_turn
from assistant.sheets import Sheets, describe_briefly, describe_edits
from assistant.store import Store
from assistant.telegram import Attachment, Button, Telegram, TelegramError, send_parts
from assistant.tools import ONLY_SENT, Registry, ToolContext

CHECK_EVERY = 2  # seconds
# A slow store must not hold up the time limit or the reply. Together with the longest run, these
# stay below the 330 s after which Cloud Run ends the request.
STORE_SECONDS = 5  # for one store call
CHECK_SECONDS = 20  # for finding out what a run changed
RETRY_REPLY_AFTER = (2, 5)

UNCHECKED = "I couldn't check whether it changed anything. Please check the sheet or the calendar."

type OnStep = Callable[[str], Awaitable[None]]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunRequest:
    run_id: str
    text: str
    sent_at: datetime
    trigger: Literal["chat", "choice"]
    attachment: Attachment | None = None


class _LimitReached(Exception):
    """No more runs today. The message is for the user."""


class Agent(Protocol):
    @property
    def version(self) -> str:
        """A conversation continues only while this stays the same."""

    async def run(
        self,
        request: RunRequest,
        history: list[dict],
        turn: dict,
        elapsed: Callable[[], float],
        on_step: OnStep,
    ) -> AgentResult: ...


@dataclass(frozen=True)
class ClaudeAgent:
    client: AsyncAnthropic
    registry: Registry
    context: Callable[[str], ToolContext]  # from a run ID
    limits: Limits
    system: str

    @cached_property
    def version(self) -> str:
        return prompt_version(self.system, self.registry.schemas())

    async def run(
        self,
        request: RunRequest,
        history: list[dict],
        turn: dict,
        elapsed: Callable[[], float],
        on_step: OnStep,
    ) -> AgentResult:
        context = replace(self.context(request.run_id), request=request.text)
        return await run_agent(
            self.client,
            self.registry,
            context,
            history,
            turn,
            self.limits,
            elapsed,
            on_step,
            system=self.system,
        )


@dataclass
class _Progress:
    """What is known about a run while it goes on."""

    request: RunRequest
    started: datetime
    step: str = "starting"
    note: str | None = None  # taken from the store, so it must go back if the run fails
    conversation_id: str = ""
    warning_id: int | None = None


class Runner:
    def __init__(
        self,
        store: Store,
        telegram: Telegram,
        agent: Agent,
        sheets: Sheets,
        limits: Limits,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        *,
        zone: ZoneInfo,
    ) -> None:
        self._store = store
        self._telegram = telegram
        self._agent = agent
        self._sheets = sheets
        self._limits = limits
        self._clock = clock
        self._sleep = sleep
        self._zone = zone

    async def handle(self, request: RunRequest) -> None:
        """Raises only if the run could not be claimed, so that only then it is tried again."""
        now = self._clock()
        if not await self._store.claim_run(request.run_id, request.trigger, now, request.text):
            log.info("Run %s was already started", request.run_id)
            return
        progress = _Progress(request, now)
        try:
            status, reply = await self._attempt(progress)
        except Exception as error:
            log.error("Run %s failed: %s", request.run_id, describe_error(error))
            why = "Something went wrong, so I couldn't finish this."
            status, reply = "failed", await self._explain(progress, why)

        # A question sent with buttons needs no other reply.
        settled = not reply or await self._reply(request.run_id, reply)
        if progress.warning_id is not None:
            await self._clear_stop_button(progress.warning_id)
        # Last, so that if the service dies before the reply, /tick still reports the run. The same
        # goes for a reply that was neither sent nor saved.
        if settled:
            try:
                await asyncio.wait_for(
                    self._store.finish_run(request.run_id, status), STORE_SECONDS
                )
            except Exception as error:
                log.error("Run %s was not closed: %s", request.run_id, describe_error(error))
        log.info(
            "Run %s ended: trigger=%s status=%s elapsed=%d",
            request.run_id,
            request.trigger,
            status,
            self._elapsed(progress),
        )

    async def _attempt(self, progress: _Progress) -> tuple[RunStatus, str]:
        """How the run ended, and what to tell the user."""
        work = asyncio.create_task(self._work(progress))
        try:
            why = await self._watch(work, progress)
        finally:
            work.cancel()  # Does nothing if it has finished.
        if why:
            await asyncio.wait({work})
            if work.cancelled():
                return "stopped", await self._explain(progress, why)
        try:
            result = work.result()
        except _LimitReached as error:
            log.warning("Run %s was refused: daily limit reached", progress.request.run_id)
            return "failed", str(error)
        except AgentError as error:
            log.warning("Run %s ended early at step: %s", progress.request.run_id, progress.step)
            return "failed", await self._explain(progress, error.user_message)
        log.info(
            "Run %s used input_tokens=%d output_tokens=%d",
            progress.request.run_id,
            result.input_tokens,
            result.output_tokens,
        )
        return "done", await self._keep(progress, result)

    async def _work(self, progress: _Progress) -> AgentResult:
        request, store = progress.request, self._store

        async def on_step(step: str) -> None:
            progress.step = step
            try:
                await store.set_step(request.run_id, step)
            except Exception as error:
                log.warning("Step of %s was not saved: %s", request.run_id, type(error).__name__)

        today = progress.started.astimezone(self._zone).date()
        if not await store.take_daily_slot(today, self._limits.daily_runs):
            raise _LimitReached(
                f"That's the limit of {self._limits.daily_runs} requests for today. It resets at "
                f"midnight, {self._zone} time, on {today + timedelta(days=1)}. "
                "Reminders and buttons still work."
            )
        conversation = await store.current_conversation(
            self._agent.version, progress.started, self._limits.idle_hours
        )
        progress.conversation_id = conversation.id
        first = not conversation.messages
        facts = await store.facts() if first else {}
        progress.note = await store.take_note()
        turn = user_turn(
            request.text,
            request.sent_at,
            facts,
            first,
            progress.note,
            request.attachment,
            zone=self._zone,
        )
        return await self._agent.run(
            request,
            conversation.messages,
            turn,
            lambda: self._elapsed(progress),
            on_step,
        )

    # Time limits

    def _elapsed(self, progress: _Progress) -> float:
        return (self._clock() - progress.started).total_seconds()

    async def _watch(self, work: asyncio.Task, progress: _Progress) -> str | None:
        """Wait for the work to end. Returns the reason if it must be stopped instead."""
        run_id, limits = progress.request.run_id, self._limits
        noticed = warned = False
        while not await self._ends_soon(work):
            elapsed = self._elapsed(progress)
            if elapsed >= limits.stop:
                log.error("Run %s hit the limit: %s", run_id, self._state(progress))
                return (
                    f"I stopped this because it took longer than {limits.stop} seconds. "
                    f"Last step: {_words(progress.step)}."
                )
            if await self._stop_requested(run_id):
                log.warning("Run %s was stopped by the user: %s", run_id, self._state(progress))
                return "Stopped, as you asked."
            if elapsed >= limits.warn and not warned:
                noticed = warned = True
                log.warning("Run %s is slow: %s", run_id, self._state(progress))
                text = (
                    f'This is taking long ({elapsed:.0f} seconds so far): "'
                    f'{_short(progress.request.text, 100)}". Now at: {_words(progress.step)}.'
                )
                buttons = [[Button("Stop", f"stop:{run_id}")]]
                progress.warning_id = await self._send(text, logging.WARNING, buttons)
            elif elapsed >= limits.notice and not noticed:
                noticed = True
                await self._send("Still working on it.", logging.WARNING)
        return None

    async def _ends_soon(self, work: asyncio.Task) -> bool:
        pause = asyncio.ensure_future(self._sleep(CHECK_EVERY))
        try:
            await asyncio.wait({work, pause}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            pause.cancel()
        return work.done()

    async def _stop_requested(self, run_id: str) -> bool:
        try:
            run = await asyncio.wait_for(self._store.get_run(run_id), STORE_SECONDS)
        except Exception as error:
            log.warning("Stop button of %s was not checked: %s", run_id, type(error).__name__)
            return False
        return run is not None and run.stop_requested

    def _state(self, progress: _Progress) -> str:
        trigger, elapsed = progress.request.trigger, self._elapsed(progress)
        return f"trigger={trigger} elapsed={elapsed:.0f} step={progress.step}"

    # Outcomes

    async def _keep(self, progress: _Progress, result: AgentResult) -> str:
        """Add the finished turn to the conversation. The work is done even if that fails."""
        run_id, reply = progress.request.run_id, result.text
        try:
            saving = self._store.append_messages(
                progress.conversation_id, result.messages, self._clock()
            )
            await asyncio.wait_for(saving, STORE_SECONDS)
            progress.note = None  # It is part of the saved turn, so it must not be given again.
        except Exception as error:
            log.error("Messages of %s were not saved: %s", run_id, describe_error(error))
            answer = _short(reply, 500) or "a question with buttons"
            asked = _short(progress.request.text, 500)
            await self._leave_note(
                progress,
                f'This chat is missing their last request, "{asked}". You answered: {answer}',
            )
        # Usually nothing is left to settle. If something is, Claude's answer may be wrong about it.
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                checked = describe_edits(await self._sheets.reconcile(run_id))
                if not reply:
                    # It ended with a question, so Claude had no chance to report what it did.
                    edits = describe_briefly(await self._store.edits_for_run(run_id))
                    actions = [a for a in await self._actions(run_id) if not _only_sent(a)]
        except Exception as error:
            log.warning("Edits of %s were not checked: %s", run_id, type(error).__name__)
            return reply or UNCHECKED
        if checked:
            checked = f"I checked the sheet again after an error.\n{checked}"
            await self._leave_note(progress, checked)
        if not reply:
            return "\n".join(filter(None, [edits, *actions]))
        return "\n\n".join(filter(None, [reply, checked]))

    async def _explain(self, progress: _Progress, why: str) -> str:
        """The message for a run without an answer. Claude sees it with the next message."""
        run_id = progress.request.run_id
        edits, actions = UNCHECKED, []
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                actions = await self._actions(run_id)
                await self._sheets.reconcile(run_id)
                edits = describe_edits(await self._store.edits_for_run(run_id))
        except Exception as error:
            log.warning("Changes of %s were not checked: %s", run_id, type(error).__name__)
        changes = "\n".join(filter(None, [edits, *actions]))
        text = f"{why}\n{changes or 'No files were changed.'}"
        asked = _short(progress.request.text, 500)
        await self._leave_note(
            progress, f'Their last request, "{asked}", ended without an answer from you. {text}'
        )
        return text

    async def _actions(self, run_id: str) -> list[str]:
        """What the run did, or may have done, outside the sheets, in words."""
        run = await self._store.get_run(run_id)
        return [*run.actions, *filter(None, [run.unsure])] if run else []

    async def _leave_note(self, progress: _Progress, text: str) -> None:
        try:
            note = "\n".join(filter(None, [progress.note, text]))
            await asyncio.wait_for(self._store.add_note(note), STORE_SECONDS)
        except Exception as error:
            log.warning(
                "Note for %s was not saved: %s", progress.request.run_id, type(error).__name__
            )
        progress.note = None

    async def _reply(self, run_id: str, text: str) -> bool:
        """Send the reply, or keep it for /tick to send. False if neither worked."""
        written_at = self._clock()
        text, error = await send_parts(self._telegram, text)
        for pause in RETRY_REPLY_AFTER:
            # Telegram gave no answer, is overloaded or is down. Anything else won't pass soon.
            if error is None or not (
                error.status is None or error.status == 429 or error.status >= 500
            ):
                break
            log.warning("%s", error)
            await self._sleep(pause)
            text, error = await send_parts(self._telegram, text)
        if error is None:
            return True
        log.error("%s", error)
        try:
            reply = Reply(run_id, text, written_at, self._clock())
            await asyncio.wait_for(self._store.save_reply(reply), STORE_SECONDS)
        except Exception as problem:
            log.error("Reply of %s was not saved: %s", run_id, describe_error(problem))
            return False
        return True

    async def _send(
        self, text: str, level: int, buttons: list[list[Button]] | None = None
    ) -> int | None:
        """A message that can't be sent never ends the run. It is logged at `level`."""
        try:
            return await self._telegram.send(text, buttons)
        except TelegramError as error:
            log.log(level, "%s", error)
            return None

    async def _clear_stop_button(self, message_id: int) -> None:
        try:
            await self._telegram.clear_buttons(message_id)
        except TelegramError as error:
            log.warning("%s", error)


def _only_sent(action: str) -> bool:
    """A question or proposal, which the user has already seen."""
    return action.startswith(ONLY_SENT)


def _short(text: str, length: int) -> str:
    return text if len(text) <= length else text[:length] + "..."


def _words(step: str) -> str:
    return step.replace("_", " ")
