import json
import logging
from copy import deepcopy
from dataclasses import dataclass
from itertools import count
from types import SimpleNamespace

import httpx2
import pytest
from anthropic import (
    APITimeoutError,
    AsyncAnthropic,
    BadRequestError,
    DefaultAsyncHttpxClient,
    NotFoundError,
)
from anthropic.types.beta import BetaMessage

from assistant.agent import WRAP_UP, AgentError, run_agent
from assistant.config import Limits

TURN = {"role": "user", "content": "watered the calathea"}
THINKING = {"type": "thinking", "thinking": "", "signature": "sig"}
FALLBACK = {
    "type": "fallback",
    "from": {"model": "claude-opus-5-6"},
    "to": {"model": "claude-opus-5-5"},
    "trigger": {"type": "refusal", "category": None},
}
REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def text(value):
    return {"type": "text", "text": value}


def call(id, name="read_sheet", **arguments):
    return {"type": "tool_use", "id": id, "name": name, "input": arguments}


def reply(*blocks, stop=None, **usage):
    has_call = any(b["type"] == "tool_use" for b in blocks)
    return {
        "id": "msg",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-6",
        "content": list(blocks),
        "stop_reason": stop or ("tool_use" if has_call else "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5} | usage,
    }


class FakeClient:
    """Plays the replies in order and keeps a copy of each request."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []  # exactly as sent
        self.requests = []  # with what Claude already has in a thread added
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **request):
        request = deepcopy(request)
        self.sent.append(request)
        if request.get("thread", {}).get("type") == "continue":
            assert not {"system", "tools"} & request.keys()
            before, last_reply = self.thread
            messages = [*before["messages"], last_reply, *request["messages"]]
            kept = {name: before[name] for name in ("system", "tools")}
            request = request | kept | {"messages": messages}
        self.requests.append(request)
        answer = self.replies.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if "thread" in request:
            self.thread = request, {"role": "assistant", "content": answer["content"]}
        return BetaMessage.model_validate(answer)


@dataclass
class Outcome:
    content: str
    is_error: bool = False
    ends_turn: bool = False


class FakeRegistry:
    def __init__(self, **outcomes):
        self.outcomes = outcomes
        self.calls = []

    def schemas(self):
        return [{"name": "read_sheet", "input_schema": {"type": "object"}}]

    async def call(self, name, raw_input, ctx):
        self.calls.append((name, raw_input))
        return self.outcomes.get(name) or Outcome(f"{name} result {len(self.calls)}")


async def run(client, registry=None, history=(), elapsed=lambda: 0.0, limits=None, steps=None):
    async def on_step(step):
        if steps is not None:
            steps.append(step)

    return await run_agent(
        client,
        registry or FakeRegistry(),
        SimpleNamespace(run_id="tg-1"),
        list(history),
        TURN,
        limits or Limits(),
        elapsed,
        on_step,
        system="the instructions",
    )


async def test_plain_answer():
    client = FakeClient(reply(THINKING, text("Saved."), text("D10 is today.")))
    result = await run(client)

    assert result.text == "Saved.\n\nD10 is today."
    assert result.messages == [
        TURN,
        {"role": "assistant", "content": [THINKING, text("Saved."), text("D10 is today.")]},
    ]


async def test_request_settings():
    client = FakeClient(reply(text("ok")))
    await run(client, elapsed=lambda: 30.0)

    request = client.requests[0]
    assert request["model"] == "claude-opus-5-6"
    assert request["max_tokens"] == 16000
    assert request["output_config"] == {"effort": "medium"}
    assert request["fallbacks"] == "default"
    assert request["betas"] == ["server-side-fallback-2026-07-01", "message-threads-2026-08-12"]
    assert request["thread"] == {"type": "create"}
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["system"] == "the instructions"
    assert request["tools"] == FakeRegistry().schemas()
    assert request["timeout"] == 150


async def test_history_is_a_prefix_of_every_request():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [THINKING, text("hello")]},
    ]
    original = deepcopy(history)
    client = FakeClient(reply(call("1")), reply(call("2")), reply(text("done")))
    clock = count(130, 4)  # passes the wrap-up time during the run
    result = await run(client, history=history, elapsed=lambda: next(clock))

    sent = [r["messages"] for r in client.requests]
    assert sent[0] == [*original, TURN]
    for before, after in zip(sent, sent[1:], strict=False):
        assert len(after) == len(before) + 2
        assert after[: len(before)] == before
    assert [*original, *result.messages][:-1] == sent[-1]
    assert history == original
    for request in client.requests:
        assert request["system"] == client.requests[0]["system"]
        assert request["tools"] == client.requests[0]["tools"]


def thread_error(code):
    body = {"error": {"type": "not_found_error", "message": "x", "details": {"error_code": code}}}
    return NotFoundError("x", response=httpx2.Response(404, request=REQUEST), body=body)


async def test_only_new_messages_are_sent_after_the_first_request():
    client = FakeClient(reply(call("1")) | {"id": "m1"}, reply(call("2")), reply(text("done")))
    result = await run(client, history=[{"role": "user", "content": "hi"}])
    assert [len(r["messages"]) for r in client.sent] == [2, 1, 1]
    assert client.sent[1]["messages"] == [result.messages[2]]
    assert client.sent[1]["thread"] == {"type": "continue", "previous_message_id": "m1"}
    fixed = ("model", "output_config", "cache_control", "betas", "fallbacks")
    assert len({json.dumps([r[name] for name in fixed]) for r in client.sent}) == 1


async def test_everything_is_sent_again_if_the_thread_is_gone():
    client = FakeClient(
        reply(call("1")),
        thread_error("thread_not_found"),
        reply(call("2")),
        reply(text("done")),
    )
    result = await run(client)
    assert result.text == "done"
    assert [len(r["messages"]) for r in client.sent] == [1, 1, 3, 5]
    for request in client.sent[2:]:
        assert "thread" not in request
        assert request["betas"] == ["server-side-fallback-2026-07-01"]
        assert request["system"] == "the instructions" and request["tools"]


async def test_threads_that_are_not_available():
    client = FakeClient(thread_error("thread_unsupported_request"), reply(text("done")))
    assert (await run(client)).text == "done"


async def test_other_error_is_not_tried_again():
    client = FakeClient(thread_error("model_not_found"), reply(text("done")))
    with pytest.raises(AgentError):
        await run(client)
    assert len(client.sent) == 1


async def test_refusal_in_a_thread_gets_the_fallback_model():
    client = FakeClient(reply(text("no"), stop="refusal"), reply(FALLBACK, text("done")))
    assert (await run(client)).text == "done"
    assert "thread" not in client.sent[1]


async def test_all_tool_results_in_one_message():
    registry = FakeRegistry(change_cells=Outcome("bad cell", is_error=True))
    client = FakeClient(
        reply(call("a", tab="Sheet1"), call("b", "change_cells", cell="D8")), reply(text("done"))
    )
    result = await run(client, registry)

    assert registry.calls == [("read_sheet", {"tab": "Sheet1"}), ("change_cells", {"cell": "D8"})]
    assert result.messages[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "a",
                "content": "read_sheet result 1",
                "is_error": False,
            },
            {
                "type": "tool_result",
                "tool_use_id": "b",
                "content": "bad cell",
                "is_error": True,
            },
        ],
    }


async def test_response_blocks_kept_unchanged():
    blocks = [FALLBACK, THINKING, call("1", tab="Sheet1")]
    client = FakeClient(reply(*blocks), reply(THINKING, text("done")))
    result = await run(client)

    assert result.messages[1] == {"role": "assistant", "content": blocks}
    assert client.requests[1]["messages"][1]["content"] == blocks
    assert result.messages[3]["content"] == [THINKING, text("done")]
    assert json.loads(json.dumps(result.messages)) == result.messages


async def test_wrap_up_added_once_after_135_s():
    now = 0.0

    class SlowRegistry(FakeRegistry):
        async def call(self, name, raw_input, ctx):
            nonlocal now
            now += 67.5  # 67.5 s, then 135 s, then later
            return await super().call(name, raw_input, ctx)

    client = FakeClient(reply(call("1")), reply(call("2")), reply(call("3")), reply(text("part")))
    result = await run(client, SlowRegistry(), elapsed=lambda: now)

    after_first, after_second, after_third = (result.messages[i]["content"] for i in (2, 4, 6))
    assert [b["type"] for b in after_first] == ["tool_result"]
    assert [b["type"] for b in after_second] == ["tool_result", "text"]
    assert after_second[1]["text"] == WRAP_UP
    assert [b["type"] for b in after_third] == ["tool_result"]


async def test_stops_after_15_rounds():
    registry = FakeRegistry()
    client = FakeClient(*(reply(call(str(n))) for n in range(20)))

    with pytest.raises(AgentError, match="steps"):
        await run(client, registry)
    assert len(registry.calls) == 15


async def test_can_answer_after_15_rounds():
    client = FakeClient(*(reply(call(str(n))) for n in range(15)), reply(text("done")))
    assert (await run(client)).text == "done"


@pytest.mark.parametrize(
    "stop",
    ["refusal", "max_tokens", "model_context_window_exceeded", "schema_enforcement_failed"],
)
async def test_no_tools_run_on_refusal_or_max_tokens(stop):
    registry = FakeRegistry()
    # A refusal is asked about once more, without a thread.
    client = FakeClient(*[reply(call("1", "change_cells"), stop=stop)] * 2)

    with pytest.raises(AgentError) as error:
        await run(client, registry)
    assert registry.calls == []
    assert error.value.user_message


async def test_ask_choice_ends_turn():
    registry = FakeRegistry(ask_choice=Outcome("Buttons sent.", ends_turn=True))
    client = FakeClient(reply(text("Let me ask."), call("1", "ask_choice"), call("2")))
    result = await run(client, registry, elapsed=lambda: 140.0)

    assert result.text == ""
    assert len(client.requests) == 1
    last = result.messages[-1]
    assert last["role"] == "user"
    assert [b["type"] for b in last["content"]] == ["tool_result", "tool_result"]
    assert [b["tool_use_id"] for b in last["content"]] == ["1", "2"]


async def test_empty_answer_is_an_error():
    with pytest.raises(AgentError):
        await run(FakeClient(reply(THINKING)))


async def test_tokens_are_added_up_with_cached_ones():
    client = FakeClient(
        reply(call("1"), cache_creation_input_tokens=100),
        reply(text("done"), cache_read_input_tokens=1000, cache_creation_input_tokens=None),
    )
    result = await run(client)

    assert (result.input_tokens, result.output_tokens) == (1120, 10)


async def test_steps_are_reported():
    steps = []
    await run(FakeClient(reply(call("1"), call("2", "append_row")), reply(text("x"))), steps=steps)
    assert steps == ["thinking", "read_sheet", "append_row", "thinking"]


def bad_request():
    response = httpx2.Response(400, request=REQUEST)
    return BadRequestError("private words", response=response, body=None)


@pytest.mark.parametrize(
    ("error", "expected"),
    [(APITimeoutError(REQUEST), "too long"), (bad_request(), "/new")],
)
async def test_claude_errors_become_plain_messages(error, expected, caplog):
    with pytest.raises(AgentError) as raised:
        await run(FakeClient(error))

    assert expected in raised.value.user_message
    assert "private words" not in str(raised.value)
    assert type(error).__name__ in caplog.text
    assert "private words" not in caplog.text


@pytest.mark.parametrize(
    ("status", "problem"),
    [
        (
            429,
            {
                "type": "rate_limit_error",
                "message": "private words",
                "details": {"error_code": "enforced_spend_limit_reached"},
            },
        ),
        (
            400,
            {
                "type": "invalid_request_error",
                "message": "You have reached your specified workspace API usage limits. "
                "private words",
            },
        ),
    ],
)
async def test_spending_limit_is_named(status, problem, caplog):
    """Through the real client, which picks the error class from the response."""

    def refuse(request):
        return httpx2.Response(status, json={"type": "error", "error": problem})

    http = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(refuse))
    async with AsyncAnthropic(api_key="test", http_client=http, max_retries=0) as client:
        with pytest.raises(AgentError) as raised:
            await run(client)

    assert "spending limit" in raised.value.user_message
    assert "few minutes" not in raised.value.user_message
    [record] = [r for r in caplog.records if r.name == "assistant.agent"]
    assert record.levelno == logging.ERROR  # So that it sends an email.
    assert problem["type"] in caplog.text
    assert "private words" not in caplog.text


async def test_logs_have_no_content(caplog):
    caplog.set_level(logging.INFO, logger="assistant.agent")
    await run(FakeClient(reply(call("1", tab="Secret tab")), reply(text("secret answer"))))

    assert "tg-1" in caplog.text and "read_sheet" in caplog.text
    assert "calathea" not in caplog.text
    assert "ecret" not in caplog.text


async def test_real_sdk_accepts_the_request():
    """The real client with a fake connection, to check parameter names and stored blocks."""
    sent = []

    def answer(request):
        sent.append(request)
        blocks = [FALLBACK, THINKING, call("1")] if len(sent) == 1 else [text("done")]
        return httpx2.Response(200, json=reply(*blocks))

    http = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(answer))
    async with AsyncAnthropic(api_key="test", http_client=http) as client:
        result = await run(client)

    body = json.loads(sent[1].content)
    assert result.text == "done"
    assert "server-side-fallback-2026-07-01" in sent[0].headers["anthropic-beta"]
    assert body["fallbacks"] == "default"
    assert body["thread"] == {"type": "continue", "previous_message_id": "msg"}
    assert [m["role"] for m in body["messages"]] == ["user"]
    assert result.messages[1]["content"] == [FALLBACK, THINKING, call("1")]
