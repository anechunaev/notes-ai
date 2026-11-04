"""Step recorder (§3.1): one `steps` row per graph step, with inputs, outputs, decisions, the
attempt number, latency (and TTFT for streamed LLM calls), tokens, cost and GPU-seconds, plus a
`tool_calls` row for tool steps.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.hashing import sha256_text
from notes_ai.core.ids import uuid7
from notes_ai.obs.costs import cost
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

MAX_FIELD_BYTES = 32 * 1024


@dataclass
class Step:
    kind: str
    name: str
    input: Any = None
    output: Any = None
    decision: dict[str, Any] = field(default_factory=dict)
    tokens_in: int | None = None
    tokens_out: int | None = None
    attempt: int = 1
    # Tool steps: {tool, args, args_hash, result_status, error_code} → a `tool_calls` row.
    tool_call: dict[str, Any] | None = None
    # LLM steps: `provider:model`, priced from prices.yaml.
    model: str | None = None
    ttft_ms: int | None = None
    gpu_seconds: float | None = None
    # Set for steps measured elsewhere (rerank: the searcher's timing); else the step's own span.
    latency_ms: int | None = None
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    def add_usage(
        self, usage: dict[str, Any] | None, response_metadata: dict[str, Any] | None = None
    ) -> None:
        if usage:
            self.tokens_in = (self.tokens_in or 0) + int(usage.get("input_tokens") or 0)
            self.tokens_out = (self.tokens_out or 0) + int(usage.get("output_tokens") or 0)
        if response_metadata:
            # Ollama reports nanoseconds on the final chunk.
            ns = int(response_metadata.get("eval_duration") or 0) + int(
                response_metadata.get("prompt_eval_duration") or 0
            )
            if ns:
                self.gpu_seconds = (self.gpu_seconds or 0.0) + ns / 1e9

    def mark_first_token(self) -> None:
        if self.ttft_ms is None:
            self.ttft_ms = int((time.perf_counter() - self._t0) * 1000)


class Recorder(Protocol):
    def step(
        self, run_id: str | None, kind: str, name: str, input: Any = None
    ) -> Any:  # AbstractAsyncContextManager[Step]
        ...


class NullRecorder:
    @asynccontextmanager
    async def step(
        self, run_id: str | None, kind: str, name: str, input: Any = None
    ) -> AsyncIterator[Step]:
        yield Step(kind, name, input)


def clip(value: Any) -> Any:
    """Large inputs/outputs are kept up to 32 KB; the rest is replaced by its hash."""
    if value is None:
        return None
    encoded = json.dumps(value, default=str, ensure_ascii=False)
    if len(encoded.encode()) <= MAX_FIELD_BYTES:
        return value
    return {
        "truncated": True,
        "sha256": sha256_text(encoded),
        "bytes": len(encoded.encode()),
        "head": encoded[: MAX_FIELD_BYTES // 2],
    }


class DbRecorder:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    @asynccontextmanager
    async def step(
        self, run_id: str | None, kind: str, name: str, input: Any = None
    ) -> AsyncIterator[Step]:
        step = Step(kind, name, input)
        started = time.perf_counter()
        error: BaseException | None = None
        try:
            yield step
        except BaseException as exc:
            error = exc
            raise
        finally:
            if run_id is not None:
                await self._write(UUID(run_id), step, started, error)

    async def _write(
        self, run_id: UUID, step: Step, started: float, error: BaseException | None
    ) -> None:
        status = (
            "ok"
            if error is None
            else ("cancelled" if isinstance(error, asyncio.CancelledError) else "error")
        )
        step_id = uuid7()
        latency = (
            step.latency_ms
            if step.latency_ms is not None
            else int((time.perf_counter() - started) * 1000)
        )
        try:
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        INSERT INTO steps (id, run_id, seq, kind, name, input, output, decision,
                                           attempt, status, started_at, latency_ms, ttft_ms,
                                           tokens_in, tokens_out, cost_usd, gpu_seconds, error)
                        VALUES (:id, :run_id,
                                (SELECT coalesce(max(seq), 0) + 1 FROM steps
                                 WHERE run_id = :run_id),
                                :kind, :name, CAST(:input AS jsonb), CAST(:output AS jsonb),
                                CAST(:decision AS jsonb), :attempt, :status,
                                now() - make_interval(secs => :elapsed), :latency, :ttft,
                                :tin, :tout, :cost, :gpu, :error)
                        """
                    ),
                    {
                        "id": step_id,
                        "run_id": run_id,
                        "kind": step.kind,
                        "name": step.name,
                        "input": _json(step.input),
                        "output": _json(step.output),
                        # Always a dict (never NULL): LLM steps also name their model.
                        "decision": _json(
                            {**step.decision, "model": step.model} if step.model else step.decision
                        ),
                        "attempt": step.attempt,
                        "status": status,
                        "elapsed": time.perf_counter() - started,
                        "latency": latency,
                        "ttft": step.ttft_ms,
                        "tin": step.tokens_in,
                        "tout": step.tokens_out,
                        "cost": cost(step.model, step.tokens_in, step.tokens_out),
                        "gpu": None if step.gpu_seconds is None else round(step.gpu_seconds, 3),
                        "error": None
                        if error is None
                        else f"{type(error).__name__}: {error}"[:2000],
                    },
                )
                if step.tool_call is not None:
                    call = step.tool_call
                    await conn.execute(
                        text(
                            """
                            INSERT INTO tool_calls (id, step_id, run_id, tool, args, args_hash,
                                                    result_status, error_code, latency_ms)
                            VALUES (:id, :step_id, :run_id, :tool, CAST(:args AS jsonb), :ah,
                                    :status, :code, :latency)
                            """
                        ),
                        {
                            "id": uuid7(),
                            "step_id": step_id,
                            "run_id": run_id,
                            "tool": call["tool"],
                            "args": _json(call.get("args") or {}),
                            "ah": call.get("args_hash") or "",
                            "status": call.get("result_status", "error" if error else "ok"),
                            "code": call.get("error_code"),
                            "latency": latency,
                        },
                    )
        except Exception:
            # Recording must never break a run.
            log.exception("recorder.write_failed", step=step.name)


def _json(value: Any) -> str | None:
    clipped = clip(value)
    return None if clipped is None else json.dumps(clipped, default=str, ensure_ascii=False)
