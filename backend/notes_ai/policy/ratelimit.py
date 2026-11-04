"""Rate limits (§4.3): an in-process token bucket per client and kind (`chat`: messages per
minute, `tools`: MCP tool calls per minute), and run slots (concurrent runs per client and in
total, since the LLM is the bottleneck). The buckets and the per-client slots are per process
(api and mcp each enforce their own; with one instance of each that bounds a compromised token
well enough). The global slots are shared by every process through Postgres advisory locks
(`run-slot:<n>`, n < max_runs_global), so api + mcp can't run twice the limit on one GPU.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

SLOT_POLL_S = 0.5


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBucket:
    """`rate` tokens per `per` seconds, bursting up to `rate`."""

    def __init__(self, rate: int, per: float = 60.0, clock=time.monotonic):
        self.rate = rate
        self.per = per
        self.clock = clock
        self._buckets: dict[object, _Bucket] = {}

    def try_take(self, key: object) -> float:
        """Take a token: 0 if allowed, else the seconds until one is available."""
        now = self.clock()
        b = self._buckets.get(key)
        if b is None:
            b = self._buckets[key] = _Bucket(float(self.rate), now)
        b.tokens = min(float(self.rate), b.tokens + (now - b.updated) * self.rate / self.per)
        b.updated = now
        if b.tokens >= 1:
            b.tokens -= 1
            return 0.0
        return (1 - b.tokens) * self.per / self.rate


class Limits:
    def __init__(self, settings: Settings, engine: AsyncEngine | None = None):
        self.buckets = {
            "chat": TokenBucket(settings.rate_chat_per_min),
            "tools": TokenBucket(settings.rate_tools_per_min),
        }
        self.per_client = settings.max_runs_per_client
        self.global_slots = settings.max_runs_global
        self.engine = engine
        self._global = asyncio.Semaphore(settings.max_runs_global)
        self._clients: dict[UUID | None, asyncio.Semaphore] = {}

    def check(self, kind: str, client_id: UUID | None) -> None:
        wait = self.buckets[kind].try_take(client_id)
        if wait:
            log.warning("policy.rate_limited", kind=kind, client_id=str(client_id))
            raise NotesAIError(
                ErrorCode.RATE_LIMITED,
                f"too many {kind} requests; retry in {wait:.0f} s",
                retry_after=wait,
            )

    @asynccontextmanager
    async def run_slot(self, client_id: UUID | None) -> AsyncIterator[None]:
        """Wait for a run slot: at most `max_runs_per_client` per client and `max_runs_global`."""
        sem = self._clients.setdefault(client_id, asyncio.Semaphore(self.per_client))
        async with sem, self._global:
            if self.engine is None:
                yield
                return
            async with self._shared_slot():
                yield

    @asynccontextmanager
    async def _shared_slot(self) -> AsyncIterator[None]:
        """One of the `max_runs_global` advisory locks, held on its own connection."""
        assert self.engine is not None
        async with self.engine.connect() as conn:
            slot = None
            while slot is None:
                for n in range(self.global_slots):
                    got = (
                        await conn.execute(
                            text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"),
                            {"k": f"run-slot:{n}"},
                        )
                    ).scalar_one()
                    if got:
                        slot = n
                        break
                await conn.commit()
                if slot is None:
                    await asyncio.sleep(SLOT_POLL_S)
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                        {"k": f"run-slot:{slot}"},
                    )
                    await conn.commit()
