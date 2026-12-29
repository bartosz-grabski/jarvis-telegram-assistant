"""The Claude tool loop for one request."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from anthropic import (
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
    EnforcedSpendLimitReachedError,
)
from anthropic.types.beta import BetaMessage, BetaUsage

from assistant.config import Limits

if TYPE_CHECKING:
    from assistant.tools import Registry, ToolContext

MODEL = "claude-opus-5-6"
MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
THREAD_BETA = "message-threads-2026-08-12"

WRAP_UP = (
    "Note from the app: time for this request is almost up. Don't look anything else up or start "
    "new changes. Answer now with what you have. Say that the answer is partial if something is "
    "unfinished, and what is left."
)

EARLY_STOPS = {
    "refusal": "Claude declined to answer this. Try wording it differently, or send /new.",
    "max_tokens": "The answer got too long to finish. Try asking for less at once.",
    "model_context_window_exceeded": "This chat has got too long. Send /new and ask again.",
}

log = logging.getLogger(__name__)


class AgentError(Exception):
    """The request can't be finished. Changes made before this stay saved."""

    def __init__(
        self, user_message: str, status: int | None = None, code: str | None = None
    ) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.status = status  # of the failed call to Claude, if there was one
        self.code = code or ""


@dataclass
class AgentResult:
    """`messages` are the new ones only. `text` is empty if the turn ended with a question."""

    text: str
    messages: list[dict]
    input_tokens: int
    output_tokens: int


async def run_agent(
    client: AsyncAnthropic,
    registry: Registry,
    ctx: ToolContext,
    history: list[dict],
    turn: dict,
    limits: Limits,
    elapsed: Callable[[], float],
    on_step: Callable[[str], Awaitable[None]],
    *,
    system: str,
) -> AgentResult:
    """Messages are only ever appended: Claude rejects a history that was edited.

    The caller must cancel this at `limits.stop`, because a retried call can run past it.
    """
    thread = _Thread(
        client,
        ctx.run_id,
        system=system,
        tools=registry.schemas(),
    )
    new = [turn]
    input_tokens = output_tokens = rounds = 0
    wrapping_up = False

    while True:
        await on_step("thinking")
        remaining = max(limits.stop - elapsed(), 1)
        response = await thread.ask([*history, *new], remaining)
        input_tokens += all_input(response.usage)
        output_tokens += response.usage.output_tokens
        calls = [b for b in response.content if b.type == "tool_use"]
        log.info(
            "Claude replied: run_id=%s stop_reason=%s tools=%s input_tokens=%d cached=%d "
            "output_tokens=%d",
            ctx.run_id,
            response.stop_reason,
            [c.name for c in calls],
            all_input(response.usage),
            response.usage.cache_read_input_tokens or 0,
            response.usage.output_tokens,
        )

        # After any other stop, a tool call may be incomplete and must not run.
        if response.stop_reason not in ("end_turn", "tool_use"):
            message = EARLY_STOPS.get(response.stop_reason or "")
            raise AgentError(message or "Claude stopped before finishing. Please try again.")
        new.append({"role": "assistant", "content": [b.to_dict() for b in response.content]})

        if response.stop_reason == "end_turn":
            text = "\n\n".join(b.text for b in response.content if b.type == "text").strip()
            if not text:
                raise AgentError("Claude finished without an answer. Please try again.")
            return AgentResult(text, new, input_tokens, output_tokens)

        if rounds == limits.max_rounds:
            raise AgentError("This took too many steps, so I stopped. Try asking for less at once.")
        rounds += 1

        # One at a time and in order, so a read after a change sees it.
        results: list[dict] = []
        ends_turn = False
        for call in calls:
            await on_step(call.name)
            outcome = await registry.call(call.name, call.input, ctx)
            ends_turn = ends_turn or outcome.ends_turn
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": outcome.content,
                    "is_error": outcome.is_error,
                }
            )
        new.append({"role": "user", "content": results})
        if ends_turn:
            return AgentResult("", new, input_tokens, output_tokens)
        if not wrapping_up and elapsed() >= limits.wrap_up:
            wrapping_up = True
            results.append({"type": "text", "text": WRAP_UP})


class _Thread:
    """Sends Claude only the messages it doesn't have yet, instead of the whole conversation.

    Claude keeps the conversation for a few minutes at best, so everything is sent again without
    a thread whenever that fails.
    """

    def __init__(self, client: AsyncAnthropic, run_id: str, **prompt: Any) -> None:
        self._client = client
        self._run_id = run_id
        self._prompt = prompt
        self._sent = 0  # how many messages Claude has, with its last reply
        self._last_id: str | None = None
        self._usable = True

    async def ask(self, messages: list[dict], seconds: float) -> BetaMessage:
        response = await self._ask_in_thread(messages, seconds) if self._usable else None
        # In a thread, Claude can refuse without trying the fallback model.
        if response is None or response.stop_reason == "refusal":
            self._usable = False
            response = await self._send(messages, seconds, **self._prompt)
        self._sent, self._last_id = len(messages) + 1, response.id
        return response

    async def _ask_in_thread(self, messages: list[dict], seconds: float) -> BetaMessage | None:
        """None if Claude can't use the thread. Such a request costs nothing."""
        if self._last_id:
            messages = messages[self._sent :]
            options: dict = {"thread": {"type": "continue", "previous_message_id": self._last_id}}
        else:
            options = {"thread": {"type": "create"}, **self._prompt}
        betas = [FALLBACK_BETA, THREAD_BETA]
        try:
            return await self._send(messages, seconds, betas=betas, **options)
        except AgentError as error:
            if not error.code.startswith("thread_"):
                raise
            return None

    async def _send(self, messages: list[dict], seconds: float, **options: Any) -> BetaMessage:
        # What is sent again is read from a cache, at a fraction of the price.
        cache = {"type": "ephemeral"}
        return await ask_claude(
            self._client, messages, seconds, self._run_id, cache_control=cache, **options
        )


async def ask_claude(
    client: AsyncAnthropic, messages: list[dict], seconds: float, run_id: str, **options: Any
) -> BetaMessage:
    """Raises AgentError if the call fails. `options` are passed on to Claude."""
    try:
        return await client.beta.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": "medium"},
            fallbacks="default",
            messages=messages,
            timeout=seconds,
            **{"betas": [FALLBACK_BETA]} | options,
        )
    except APIError as error:
        # The error's own text can quote the conversation, so it is neither logged nor chained.
        status = kind = code = None
        if isinstance(error, APIStatusError):
            status, kind, code = error.status_code, error.type, error.error_code
        # Waiting doesn't help against a spending limit, so it is worth an email.
        out_of_money = _is_spending_limit(error)
        log.log(
            logging.ERROR if out_of_money else logging.WARNING,
            "Claude call failed: run_id=%s error=%s status=%s type=%s code=%s",
            run_id,
            type(error).__name__,
            status,
            kind,
            code,
        )
        raise AgentError(_explain(error, status), status, code) from None


def _explain(error: APIError, status: int | None) -> str:
    if isinstance(error, APITimeoutError):
        return "Claude took too long to answer. Please try again."
    if _is_spending_limit(error):
        return "The Claude spending limit was reached. Check the limits in the Claude Console."
    if status in (400, 413):
        return (
            "Claude couldn't process this chat. Send /new and ask again. "
            "If that doesn't help, check the spending limit in the Claude Console."
        )
    if status in (401, 402, 403):
        return "Claude refused the connection. Check the API key and credit in the Claude Console."
    return "Claude isn't available right now. Please try again in a few minutes."


def _is_spending_limit(error: APIError) -> bool:
    """The account's own cap has an error class. A limit set in the Console is a plain 400."""
    if isinstance(error, EnforcedSpendLimitReachedError):
        return True
    text = error.api_message if isinstance(error, APIStatusError) else None
    return (
        bool(text)
        and text.startswith("You have reached your specified")
        and ("API usage limits" in text)
    )


def all_input(usage: BetaUsage) -> int:
    """`input_tokens` alone leaves out what was written to or read from the cache."""
    cached = (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0)
    return usage.input_tokens + cached
