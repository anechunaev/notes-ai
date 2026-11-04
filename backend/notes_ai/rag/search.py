"""Hybrid search (§2.4): lexical + vector branches → RRF → rerank → per-note cap → top k
→ folder expansion (the opening chunk of sibling notes in the top project folders).

The scope and metadata filters are one SQL fragment applied inside *both* branches (and again
when loading the fused rows), so out-of-scope chunks never reach fusion, reranking or a prompt.
Degraded modes: no embedder → lexical only; no reranker → RRF order. Any failure of either
(a typed error, a timeout, a malformed reply) degrades; it never fails the search. The outcome of
each call is reported to the degraded tracker (the UI banner, obs/degraded.py).
"""

import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.retry import as_upstream_error
from notes_ai.ingest.embed import Embedder, OllamaEmbedder, QueryEmbeddingCache, vector_literal
from notes_ai.ingest.reembed import ActiveModel, Embedding
from notes_ai.obs.degraded import DegradedTracker, NullTracker
from notes_ai.obs.logging import get_logger
from notes_ai.policy.scope import SCOPE_SQL, Scope
from notes_ai.rag.folders import FolderContext, FolderIndex
from notes_ai.rag.fusion import cap_per_group, rrf
from notes_ai.rag.rerank import Reranker, TEIReranker
from notes_ai.rag.stopwords import content_terms
from notes_ai.vault.guard import folder_of, normalize

log = get_logger(__name__)

BRANCH_LIMIT = 50
EF_SEARCH = 100
TITLE_BOOST = 0.5


@dataclass(frozen=True)
class SearchFilters:
    folder: str | None = None
    tags: tuple[str, ...] = ()
    modified_after: datetime | None = None
    modified_before: datetime | None = None


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: UUID
    note_id: UUID
    path: str
    title: str
    heading_path: list[str]
    line_start: int
    line_end: int
    text: str
    score: float
    chunk_hash: str
    via: str = "search"  # "search": ranked hit; "folder": a sibling added by folder expansion

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["chunk_id"], d["note_id"] = str(self.chunk_id), str(self.note_id)
        return d


@dataclass
class SearchResult:
    chunks: list[RetrievedChunk]
    degraded: list[str] = field(default_factory=list)
    timings_ms: dict[str, int] = field(default_factory=dict)
    candidates: dict[str, int] = field(default_factory=dict)
    folders: list[FolderContext] = field(default_factory=list)  # folders of the returned chunks
    # How reranking went: ok | skipped (too few candidates) | disabled | degraded.
    rerank: str = "skipped"


def build_where(scope: Scope, filters: SearchFilters | None) -> tuple[str, dict[str, Any]]:
    """The shared filter for both branches. Expects `chunks c JOIN notes n`."""
    filters = filters or SearchFilters()
    clauses = ["n.deleted_at IS NULL", SCOPE_SQL]
    params: dict[str, Any] = scope.sql_params()
    if filters.folder:
        folder = normalize(filters.folder)
        escaped = folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append("n.path LIKE :folder_prefix ESCAPE '\\'")
        params["folder_prefix"] = f"{escaped}/%"
    if filters.tags:
        clauses.append(
            "EXISTS (SELECT 1 FROM note_tags t WHERE t.note_id = n.id AND t.tag = ANY(:tags))"
        )
        params["tags"] = [t.lower().lstrip("#") for t in filters.tags]
    if filters.modified_after:
        clauses.append("n.mtime >= :modified_after")
        params["modified_after"] = filters.modified_after
    if filters.modified_before:
        clauses.append("n.mtime < :modified_before")
        params["modified_before"] = filters.modified_before
    return " AND ".join(clauses), params


class Searcher:
    def __init__(
        self,
        engine: AsyncEngine,
        settings: Settings,
        *,
        embedder: Embedder | None,
        reranker: Reranker | None,
        tracker: DegradedTracker | None = None,
        make_embedder: Callable[[Embedding], Embedder] | None = None,
    ):
        self.engine = engine
        self.settings = settings
        self.tracker = tracker or NullTracker()
        self.queries = QueryEmbeddingCache(embedder) if embedder is not None else None
        # Queries are embedded with the model the index holds (ingest/reembed.py), which differs
        # from EMBED_MODEL while a re-embed runs.
        self.make_embedder = make_embedder
        self.active = ActiveModel(engine) if make_embedder is not None else None
        self._other: dict[Embedding, QueryEmbeddingCache] = {}
        self.reranker = reranker if settings.rerank_enabled else None
        self.folders = FolderIndex(engine, settings.rrf_k)

    @classmethod
    def from_settings(
        cls, engine: AsyncEngine, settings: Settings, tracker: DegradedTracker | None = None
    ) -> "Searcher":
        return cls(
            engine,
            settings,
            embedder=OllamaEmbedder.from_settings(settings),
            reranker=TEIReranker.from_settings(settings) if settings.rerank_enabled else None,
            tracker=tracker,
            make_embedder=lambda e: OllamaEmbedder(
                settings.embed_base_url or settings.llm_base_url,
                e.model,
                e.dim,
                timeout_s=settings.embed_timeout.total_seconds(),
            ),  # fmt: skip
        )

    async def aclose(self) -> None:
        caches = [self.queries, *self._other.values()]
        for client in (*(c.embedder for c in caches if c), self.reranker):
            if hasattr(client, "aclose"):
                await client.aclose()

    async def _query_cache(self) -> QueryEmbeddingCache | None:
        if self.queries is None or self.active is None or self.make_embedder is None:
            return self.queries
        active = await self.active.get()
        if active is None or active.model == self.queries.embedder.model:
            return self.queries
        if active not in self._other:
            self._other[active] = QueryEmbeddingCache(self.make_embedder(active))
        return self._other[active]

    async def search(
        self,
        query: str,
        scope: Scope,
        filters: SearchFilters | None = None,
        k: int | None = None,
    ) -> SearchResult:
        k = k or self.settings.retrieval_k
        scope = scope.with_excludes(self.settings.exclude_globs)
        where, params = build_where(scope, filters)
        result = SearchResult([])
        started = time.perf_counter()

        # The lexical branch runs while the query is being embedded (§5.1).
        lexical_task = asyncio.create_task(self._lexical(query, where, params))
        qvec: list[float] | None = None
        queries = await self._query_cache()
        if queries is not None:
            try:
                qvec = await queries.embed_query(query)
                await self.tracker.report("embed", ok=True)
            except Exception as exc:
                error = as_upstream_error(exc, "embedder").message
                log.warning("rag.degraded", dependency="embed", error=error[:200])
                await self.tracker.report("embed", ok=False, detail=error)
        if qvec is None:
            result.degraded.append("embed")
        lexical = await lexical_task
        vector = await self._vector(qvec, where, params) if qvec is not None else []
        result.timings_ms["branches"] = _ms(started)
        result.candidates = {"lexical": len(lexical), "vector": len(vector)}

        fused = rrf({"lex": lexical, "vec": vector}, k=self.settings.rrf_k)
        fused = fused[: self.settings.rerank_depth]
        rows = await self._load([cid for cid, _ in fused], where, params)
        candidates = [(rows[cid], score) for cid, score in fused if cid in rows]

        if len(candidates) > self.settings.rerank_min_candidates and self.reranker is not None:
            t = time.perf_counter()
            try:
                scores = await self.reranker.rerank(
                    query, [f"{r['title_prefix']}\n{r['text']}" for r, _ in candidates]
                )
                candidates = sorted(
                    ((r, s) for (r, _), s in zip(candidates, scores, strict=True)),
                    key=lambda rs: (-rs[1], str(rs[0]["id"])),
                )
                result.rerank = "ok"
                await self.tracker.report("rerank", ok=True)
            except Exception as exc:
                error = as_upstream_error(exc, "reranker").message
                log.warning("rag.degraded", dependency="rerank", error=error[:200])
                await self.tracker.report("rerank", ok=False, detail=error)
                result.degraded.append("rerank")
                result.rerank = "degraded"
            result.timings_ms["rerank"] = _ms(t)
        elif not self.settings.rerank_enabled:
            result.rerank = "disabled"
            await self.tracker.report("rerank", ok=True)
        elif self.reranker is None:
            result.degraded.append("rerank")
            result.rerank = "degraded"

        capped = cap_per_group(
            candidates, key=lambda rs: rs[0]["note_id"], cap=self.settings.max_chunks_per_note
        )
        result.chunks = [_chunk(r, score) for r, score in capped[:k]]
        if self.settings.folder_expand_enabled:
            t = time.perf_counter()
            await self._expand_folders(result, query, qvec, where, params)
            result.timings_ms["folders"] = _ms(t)
        result.timings_ms["total"] = _ms(started)
        return result

    async def _expand_folders(
        self,
        result: SearchResult,
        query: str,
        qvec: list[float] | None,
        where: str,
        params: dict[str, Any],
    ) -> None:
        """Group the hits by folder and add the sibling notes of the best project folders.

        Candidate folders are those of the ranked chunks and those whose summary matches the
        query, fused with RRF. `collection` folders are never expanded. Siblings go through the
        same `where` as every other row, so scope holds.
        """
        s = self.settings
        from_chunks = [f for f in dict.fromkeys(folder_of(c.path) for c in result.chunks) if f]
        from_summaries = await self.folders.hits(content_terms(query), qvec, where, params)
        candidates = [f for f, _ in rrf({"chunks": from_chunks, "summaries": from_summaries})]
        contexts = await self.folders.contexts(candidates, where, params)
        expand = [f for f in candidates if f in contexts and contexts[f].expandable]
        expand = expand[: s.folder_expand_max_folders]
        room = max(0, s.evidence_max - len(result.chunks))
        if expand and room:
            rows = await self.folders.openings(
                expand, [c.note_id for c in result.chunks], where, params
            )
            per_folder = cap_per_group(
                rows, key=lambda r: r["folder"], cap=s.folder_expand_per_folder
            )
            # Fill in folder rank order, so the best folder is complete before the next starts.
            per_folder.sort(key=lambda r: expand.index(r["folder"]))
            result.chunks += [_chunk(r, 0.0, via="folder") for r in per_folder[:room]]
        present = {folder_of(c.path) for c in result.chunks}
        result.folders = [contexts[f] for f in candidates if f in present and f in contexts]

    async def _lexical(self, query: str, where: str, params: dict[str, Any]) -> list[UUID]:
        # plainto_tsquery ANDs every word; questions ("do I have notes about X") would match
        # nothing, so the terms are OR-ed and ts_rank_cd rewards chunks that match more of them.
        # Function words are dropped from the query first (see rag/stopwords.py).
        sql = text(
            f"""
            WITH q AS (
                SELECT CAST(replace(CAST(plainto_tsquery('simple', f_unaccent(:terms)) AS text),
                                    '&', '|') AS tsquery) AS tsq
            )
            SELECT c.id
            FROM chunks c JOIN notes n ON n.id = c.note_id, q
            WHERE c.tsv @@ q.tsq AND {where}
            ORDER BY ts_rank_cd(c.tsv, q.tsq) + :boost * similarity(n.title, :q) DESC, c.id
            LIMIT :limit
            """
        )
        if not query.strip():
            return []
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                sql,
                {
                    **params,
                    "q": query,
                    "terms": content_terms(query),
                    "boost": TITLE_BOOST,
                    "limit": BRANCH_LIMIT,
                },
            )
            return [r.id for r in rows]

    async def _vector(self, qvec: list[float], where: str, params: dict[str, Any]) -> list[UUID]:
        # Filtered HNSW can return fewer than LIMIT rows; iterative scans keep searching (§5.1).
        sql = text(
            f"""
            WITH r AS MATERIALIZED (
                SELECT c.id, c.embedding <=> CAST(:qvec AS vector) AS distance
                FROM chunks c JOIN notes n ON n.id = c.note_id
                WHERE c.embedding IS NOT NULL AND {where}
                ORDER BY distance
                LIMIT :limit
            )
            SELECT id FROM r ORDER BY distance, id
            """
        )
        async with self.engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL hnsw.ef_search = {EF_SEARCH}"))
            await conn.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            rows = await conn.execute(
                sql, {**params, "qvec": vector_literal(qvec), "limit": BRANCH_LIMIT}
            )
            return [r.id for r in rows]

    async def _load(
        self, ids: list[UUID], where: str, params: dict[str, Any]
    ) -> dict[UUID, dict[str, Any]]:
        if not ids:
            return {}
        sql = text(
            f"""
            SELECT c.id, c.note_id, n.path, n.title, c.heading_path, c.line_start, c.line_end,
                   c.text, c.chunk_hash, c.title_prefix
            FROM chunks c JOIN notes n ON n.id = c.note_id
            WHERE c.id = ANY(:ids) AND {where}
            """
        )
        async with self.engine.connect() as conn:
            rows = await conn.execute(sql, {**params, "ids": ids})
            return {r.id: dict(r._mapping) for r in rows}


def _chunk(r: dict[str, Any], score: float, via: str = "search") -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=r["id"],
        note_id=r["note_id"],
        path=r["path"],
        title=r["title"],
        heading_path=list(r["heading_path"]),
        line_start=r["line_start"],
        line_end=r["line_end"],
        text=r["text"],
        score=float(score),
        chunk_hash=r["chunk_hash"],
        via=via,
    )


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
