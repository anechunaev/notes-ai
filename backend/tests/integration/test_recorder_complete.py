"""M5 acceptance: every run has complete step records (inputs, outputs, decisions, retries,
latency, cost), run totals are the sums of their steps, and `resolved` follows undo."""

from decimal import Decimal
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from sqlalchemy import text

from notes_ai.obs import costs
from notes_ai.orchestrator.models import Models
from notes_ai.orchestrator.runtime import runtime
from tests.integration.test_chat import ask, indexed, make_client, new_session, searcher  # noqa: F401

USAGE = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
OLLAMA = {"eval_duration": 1_500_000_000, "prompt_eval_duration": 500_000_000}


class MeteredChat(GenericFakeChatModel):
    """Streams like Ollama: text chunks, then a final empty chunk with usage and durations."""

    async def _astream(self, *args: Any, **kwargs: Any):
        async for chunk in super()._astream(*args, **kwargs):
            yield chunk
        yield ChatGenerationChunk(
            message=AIMessageChunk(content="", usage_metadata=USAGE, response_metadata=OLLAMA)
        )


def metered(*replies: str) -> GenericFakeChatModel:
    return GenericFakeChatModel(
        messages=iter(
            [AIMessage(r, usage_metadata=USAGE, response_metadata=OLLAMA) for r in replies]
        )
    )


async def test_every_step_is_complete_and_runs_sum_their_steps(engine, indexed, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        costs, "load_prices", lambda path=None: {"fake:chat": (Decimal(1), Decimal(2))}
    )
    models = Models(
        # No valid citation → one strict regeneration (attempt 2), which cites.
        chat=MeteredChat(
            messages=iter(
                [AIMessage("You planned a roguelike."), AIMessage("You planned a roguelike [1].")]
            )
        ),  # fmt: skip
        router=metered('{"route": "retrieve"}'),
        utility=metered("q"),
        chat_name="fake:chat",
        router_name="fake:chat",
    )
    client = await make_client(engine)
    async with runtime(indexed, engine, models=models, searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        await ask(rt, sid, client, "Do I have notes about video game ideas?")

    async with engine.connect() as conn:
        run = (
            await conn.execute(text("SELECT * FROM runs WHERE session_id = :s"), {"s": sid})
        ).one()
        steps = (
            await conn.execute(
                text("SELECT * FROM steps WHERE run_id = :r ORDER BY seq"), {"r": run.id}
            )
        ).all()

    assert [(s.kind, s.name, s.attempt) for s in steps] == [
        ("llm", "route", 1),
        ("retrieve", "search_notes", 1),
        ("rerank", "rerank", 1),
        ("llm", "respond", 1),
        ("llm", "respond_strict", 2),
        ("cite_check", "cite_check", 1),
    ]
    for s in steps:
        assert s.input is not None and s.output is not None and s.decision is not None, s.name
        assert s.status == "ok" and s.latency_ms is not None and s.cost_usd is not None
        assert s.started_at is not None
    llm = [s for s in steps if s.kind == "llm"]
    for s in llm:
        assert (s.tokens_in, s.tokens_out) == (100, 20), s.name
        assert s.gpu_seconds == Decimal("2.000") and s.decision["model"] == "fake:chat"
        # $1 / $2 per 1M tokens.
        assert s.cost_usd == Decimal("0.000140")
    assert all(s.ttft_ms is not None for s in llm if s.name.startswith("respond"))
    strict = next(s for s in steps if s.name == "respond_strict")
    assert strict.decision["retry_of"] == "respond"
    rerank = next(s for s in steps if s.kind == "rerank")
    # The test searcher has no reranker while reranking is on: degraded, recorded as such.
    assert rerank.decision["outcome"] == "degraded" and "candidates" in rerank.decision

    assert run.status == "completed" and run.resolved is True
    assert run.tokens_in == 300 and run.tokens_out == 60
    assert run.cost_usd == sum(s.cost_usd for s in steps)
    assert run.gpu_seconds == Decimal("6.000")
    assert run.ttft_ms is not None and run.latency_ms >= run.ttft_ms
