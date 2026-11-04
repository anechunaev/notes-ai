"""Re-embedding after an embedding model change (§4.2), through a shadow column.

`service_state['index.embedding'] = {model, dim}` names the embedding the index (`chunks.embedding`,
`folders.embedding`) holds; search embeds queries with that model, not with `EMBED_MODEL`, so it
stays correct while a re-embed runs. When ingest starts with a different `EMBED_MODEL`/`EMBED_DIM`:
1. `reembed_begin(dim)` (a SECURITY DEFINER function, migration 0008) adds `embedding_next` /
   `embedding_next_model` columns, `index.reembed` records the target, and every live note gets a
   `reembed` job (only where no job is queued: an `event` job is never overwritten).
2. The worker fills `embedding_next` per note. While the re-embed runs, every indexed note is also
   re-embedded right after indexing, so new and changed chunks don't fall behind.
3. Once no live chunk lacks `embedding_next`, all folder summaries are re-embedded, `reembed_swap()`
   swaps the columns in and rebuilds the HNSW indexes in one transaction; `index.embedding`
   becomes the target. Search picks the new model up within `ACTIVE_TTL_S`.
Setting `EMBED_MODEL` back before the swap aborts the re-embed (`reembed_abort()`).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.ingest import state
from notes_ai.ingest.embed import Embedder, vector_literal
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

ACTIVE = "index.embedding"
PENDING = "index.reembed"
ACTIVE_TTL_S = 30.0
LOCK = "reembed"


@dataclass(frozen=True)
class Embedding:
    model: str
    dim: int

    @classmethod
    def from_settings(cls, settings: Settings) -> "Embedding":
        return cls(settings.embed_model, settings.embed_dim)

    @classmethod
    def from_state(cls, value: dict[str, Any] | None) -> "Embedding | None":
        if not value or "model" not in value:
            return None
        return cls(str(value["model"]), int(value["dim"]))

    def to_state(self) -> dict[str, Any]:
        return {"model": self.model, "dim": self.dim}


async def read(conn: AsyncConnection) -> tuple[Embedding | None, Embedding | None]:
    """(active, pending target)."""
    states = await state.get_states(conn, ACTIVE, PENDING)
    return Embedding.from_state(states.get(ACTIVE)), Embedding.from_state(states.get(PENDING))


class ActiveModel:
    """The index's embedding model for query time, cached for `ACTIVE_TTL_S`."""

    def __init__(self, engine: AsyncEngine, ttl_s: float = ACTIVE_TTL_S):
        self.engine = engine
        self.ttl_s = ttl_s
        self._value: Embedding | None = None
        self._at = float("-inf")

    async def get(self) -> Embedding | None:
        if time.monotonic() - self._at > self.ttl_s:
            try:
                async with self.engine.connect() as conn:
                    self._value, _ = await read(conn)
            except Exception as exc:  # keep the last known value
                log.warning("reembed.active_unknown", error=str(exc)[:200])
            self._at = time.monotonic()
        return self._value


class Reembedder:
    def __init__(
        self,
        engine: AsyncEngine,
        settings: Settings,
        make_embedder: Callable[[Embedding], Embedder],
    ):
        self.engine = engine
        self.target = Embedding.from_settings(settings)
        self.make_embedder = make_embedder
        self.pending: Embedding | None = None
        self._embedder: Embedder | None = None

    @property
    def embedder(self) -> Embedder:
        if self._embedder is None:
            self._embedder = self.make_embedder(self.target)
        return self._embedder

    async def start(self) -> Embedding:
        """Reconcile the configured model with the index. Returns the embedding the indexer
        must write to `embedding` (the active one)."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": LOCK}
            )
            active, pending = await read(conn)
            if active is None:  # first start (or before M6): the index is what's configured
                await state.set_state(conn, ACTIVE, self.target.to_state())
                return self.target
            if active == self.target:
                if pending is not None:
                    log.info("reembed.aborted", model=pending.model)
                    await conn.execute(text("SELECT reembed_abort()"))
                    await state.clear_state(conn, PENDING)
                    await conn.execute(text("DELETE FROM ingest_jobs WHERE reason = 'reembed' "
                                            "AND status = 'queued'"))  # fmt: skip
                self.pending = None
                return active
            if pending != self.target:
                await conn.execute(text("SELECT reembed_begin(:dim)"), {"dim": self.target.dim})
                await state.set_state(
                    conn, PENDING, {**self.target.to_state(), "from": active.model}
                )
                queued = await conn.execute(
                    text(
                        "INSERT INTO ingest_jobs (path, reason) "
                        "SELECT path, 'reembed' FROM notes WHERE deleted_at IS NULL "
                        "ON CONFLICT (path) WHERE status = 'queued' DO NOTHING"
                    )
                )
                log.info(
                    "reembed.started", model=self.target.model, dim=self.target.dim,
                    previous=active.model, notes=queued.rowcount,
                )  # fmt: skip
            self.pending = self.target
            return active

    async def process(self, path: str) -> int:
        """Fill `embedding_next` for the chunks of one note. Returns how many were embedded."""
        if self.pending is None:
            return 0
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT c.id, c.title_prefix, c.text FROM chunks c "
                        "JOIN notes n ON n.id = c.note_id "
                        "WHERE n.path = :p AND n.deleted_at IS NULL AND (c.embedding_next IS NULL "
                        "  OR c.embedding_next_model IS DISTINCT FROM :m) ORDER BY c.ord"
                    ),
                    {"p": path, "m": self.target.model},
                )
            ).all()
        if not rows:
            return 0
        vectors = await self.embedder.embed([f"{r.title_prefix}\n\n{r.text}" for r in rows])
        async with self.engine.begin() as conn:
            for row, vec in zip(rows, vectors, strict=True):
                await conn.execute(
                    text(
                        "UPDATE chunks SET embedding_next = CAST(:v AS vector), "
                        "embedding_next_model = :m WHERE id = :id"
                    ),
                    {"v": vector_literal(vec), "m": self.target.model, "id": row.id},
                )
        return len(rows)

    async def maybe_swap(self) -> bool:
        """Swap the shadow columns in once every live chunk has one. True if it swapped."""
        if self.pending is None:
            return False
        async with self.engine.connect() as conn:
            busy = (
                await conn.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM ingest_jobs WHERE reason = 'reembed' "
                        "AND status IN ('queued', 'running'))"
                    )
                )
            ).scalar_one()
            if busy:
                return False
            missing = (
                await conn.execute(
                    text(
                        "SELECT n.path FROM chunks c JOIN notes n ON n.id = c.note_id "
                        "WHERE n.deleted_at IS NULL AND (c.embedding_next IS NULL "
                        "  OR c.embedding_next_model IS DISTINCT FROM :m) LIMIT 1"
                    ),
                    {"m": self.target.model},
                )
            ).first()
            # All of them: a summary rewritten during the re-embed has a stale next vector.
            folders = (
                await conn.execute(
                    text("SELECT path, summary FROM folders WHERE summary IS NOT NULL")
                )
            ).all()
        if missing is not None:  # a job was lost: queue the note again
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO ingest_jobs (path, reason) VALUES (:p, 'reembed') "
                        "ON CONFLICT (path) WHERE status = 'queued' DO NOTHING"
                    ),
                    {"p": missing.path},
                )
            return False
        if folders:
            vectors = await self.embedder.embed([f"{f.path}\n\n{f.summary}" for f in folders])
            async with self.engine.begin() as conn:
                for folder, vec in zip(folders, vectors, strict=True):
                    await conn.execute(
                        text(
                            "UPDATE folders SET embedding_next = CAST(:v AS vector), "
                            "embedding_next_model = :m WHERE path = :p"
                        ),
                        {"v": vector_literal(vec), "m": self.target.model, "p": folder.path},
                    )
        async with self.engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": LOCK}
            )
            _, pending = await read(conn)
            if pending != self.target:
                return False
            await conn.execute(text("SELECT reembed_swap()"))
            await state.set_state(conn, ACTIVE, self.target.to_state())
            await state.clear_state(conn, PENDING)
        log.info("reembed.swapped", model=self.target.model, dim=self.target.dim)
        self.pending = None
        return True


async def progress(conn: AsyncConnection) -> dict[str, Any] | None:
    """The running re-embed for /health (`ingest_lag.detail.reembed`): target, chunks done."""
    _, pending = await read(conn)
    if pending is None:
        return None
    row = (
        await conn.execute(
            text(
                "SELECT count(*) AS total, count(c.embedding_next) AS done FROM chunks c "
                "JOIN notes n ON n.id = c.note_id WHERE n.deleted_at IS NULL"
            )
        )
    ).one()
    return {**pending.to_state(), "chunks": row.total, "done": row.done}
