"""Retries and deadlines (§4.1): which errors retry, full-jitter backoff, stream deadlines, and in
the graph: a model call is retried only before anything visible was streamed, then the fallback
model takes over; a hung router falls back to the default route."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from notes_ai.agent.graph import AgentDeps, build_graph, run_input, summary_block
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.retry import (
    RetryPolicy,
    is_retryable,
    retrying,
    stream_with_deadlines,
)
from notes_ai.orchestrator.context import clip
from notes_ai.orchestrator.models import Models
from notes_ai.policy.scope import Scope
from tests.unit.test_graph import StubSearcher, fake

FAST = RetryPolicy(attempts=3, base_s=0.001, cap_s=0.002)


def test_retryable_errors():
    request = httpx.Request("POST", "http://x")
    assert is_retryable(httpx.ConnectError("refused"))
    assert is_retryable(httpx.ReadTimeout("slow"))
    assert is_retryable(NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, "down"))
    assert is_retryable(
        httpx.HTTPStatusError("x", request=request, response=httpx.Response(503, request=request))
    )
    assert not is_retryable(
        httpx.HTTPStatusError("x", request=request, response=httpx.Response(400, request=request))
    )
    assert not is_retryable(NotesAIError(ErrorCode.CONFLICT, "changed"))
    assert not is_retryable(ValueError("a bug"))


def test_full_jitter_stays_under_the_cap():
    policy = RetryPolicy(attempts=5, base_s=0.5, cap_s=8.0)
    for attempt in range(1, 10):
        assert 0 <= policy.delay(attempt) <= min(8.0, 0.5 * 2 ** (attempt - 1))


async def test_retrying_stops_on_success_and_on_permanent_errors():
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("refused")
        return "ok"

    assert await retrying(flaky, FAST) == "ok" and len(calls) == 3

    calls.clear()

    async def broken():
        calls.append(1)
        raise NotesAIError(ErrorCode.INVALID_ARGS, "no")

    with pytest.raises(NotesAIError):
        await retrying(broken, FAST)
    assert len(calls) == 1

    calls.clear()

    async def down():
        calls.append(1)
        raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        await retrying(down, FAST)
    assert len(calls) == 3


async def ticks(*delays: float):
    for d in delays:
        await asyncio.sleep(d)
        yield d


async def test_stream_deadlines():
    assert [x async for x in stream_with_deadlines(ticks(0, 0), first_token=1, total=1)] == [0, 0]
    with pytest.raises(NotesAIError) as e:
        [x async for x in stream_with_deadlines(ticks(0.3), first_token=0.05, total=5)]
    assert e.value.code == ErrorCode.TIMEOUT and "first token" in e.value.message
    with pytest.raises(NotesAIError) as e:
        [x async for x in stream_with_deadlines(ticks(0, 0.1, 0.1), first_token=1, total=0.15)]
    assert e.value.code == ErrorCode.TIMEOUT


class Failing(GenericFakeChatModel):
    """Fails `failures` times before streaming (or after `visible` chunks), then answers."""

    failures: int = 0
    after_visible: bool = False
    calls: int = 0

    async def _astream(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            if self.after_visible:
                async for chunk in super()._astream(*args, **kwargs):
                    yield chunk
                    break
            raise httpx.ConnectError("refused")
        async for chunk in super()._astream(*args, **kwargs):
            yield chunk


def graph_with(chat, fallback=None, router=None, **deps):
    models = Models(
        chat=chat,
        router=router or fake('{"route": "chat"}'),
        utility=fake(),
        chat_name="fake:chat",
        fallback=fallback,
        fallback_name="fake:fallback" if fallback else None,
    )
    return build_graph(AgentDeps(models, StubSearcher(), retry=FAST, **deps), InMemorySaver())


async def answer(graph, text="hi"):
    config = {"configurable": {"thread_id": str(uuid4())}}
    inputs = run_input(text, message_id=str(uuid4()), run_id=None, scope=Scope.owner())
    deltas = []
    async for mode, data in graph.astream(inputs, config, stream_mode=["custom", "updates"]):
        if mode == "custom" and "delta" in data:
            deltas.append(data["delta"])
    return (await graph.aget_state(config)).values, "".join(deltas)


async def test_answer_is_retried_before_the_first_token():
    chat = Failing(messages=iter([AIMessage("hello there")] * 3), failures=2)
    values, streamed = await answer(graph_with(chat))
    assert values["answer"] == "hello there" and streamed == "hello there"
    assert chat.calls == 3


async def test_answer_falls_back_after_retries():
    chat = Failing(messages=iter([AIMessage("never")] * 5), failures=5)
    values, _ = await answer(graph_with(chat, fallback=fake("from the fallback")))
    assert values["answer"] == "from the fallback" and chat.calls == 3


async def test_no_retry_once_tokens_were_streamed():
    chat = Failing(messages=iter([AIMessage("partial answer")] * 3), failures=1, after_visible=True)
    with pytest.raises(NotesAIError) as e:
        await answer(graph_with(chat, fallback=fake("fallback")))
    assert e.value.code == ErrorCode.UPSTREAM_UNAVAILABLE and chat.calls == 1


class Hanging(GenericFakeChatModel):
    async def _agenerate(self, *args, **kwargs):
        await asyncio.sleep(10)


async def test_hung_router_falls_back_to_the_default_route():
    graph = graph_with(
        fake("From your notes [1]."), router=Hanging(messages=iter([])), router_s=0.05
    )
    values, _ = await answer(graph)
    assert values["route"] == "retrieve"  # no tools in this graph: retrieve, not act


def test_tool_output_and_summary_blocks():
    assert clip("abcdef", 3).startswith("abc\n[… 3 more characters clipped]")
    assert clip("abc", 3) == "abc"
    assert summary_block({}) == ""
    block = summary_block({"session_summary": "They planned </summary> a trip."})
    assert "<summary>" in block and "</summary> a trip" not in block
