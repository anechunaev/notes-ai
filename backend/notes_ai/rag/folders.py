"""Folders in retrieval (§2.4): a folder groups the notes of one project.

`Searcher.search` asks this module for three things, all filtered by the same `where` fragment
as the chunk branches (scope + metadata filters on `notes n`):
- `hits`: folders whose summary matches the query (lexical + vector, fused with RRF);
- `contexts`: per folder, its in-scope members and, when usable, its kind and summary;
- `openings`: the first chunk of each member note not yet in the evidence (sibling expansion).

A summary is derived from every member, so it is usable only when no live member is outside
the caller's scope: a client that can't see one note of a folder never sees its summary.
"""

from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.ingest.embed import vector_literal
from notes_ai.policy.scope import SCOPE_SQL
from notes_ai.rag.fusion import rrf

HITS_LIMIT = 3
BRANCH_LIMIT = 10


def usable_sql(where: str) -> str:
    """`folders f` may be shown: a member passes `where`, and no live member is out of scope."""
    return (
        f"EXISTS (SELECT 1 FROM notes n WHERE n.folder = f.path AND {where}) "
        "AND NOT EXISTS (SELECT 1 FROM notes n WHERE n.folder = f.path "
        f"  AND n.deleted_at IS NULL AND NOT {SCOPE_SQL})"
    )


@dataclass(frozen=True)
class FolderContext:
    path: str
    # None when there is no usable summary (summaries off, not generated yet, or withheld).
    kind: str | None
    summary: str | None
    members: list[dict[str, str]] = field(default_factory=list)  # [{path, title}], in scope

    @property
    def expandable(self) -> bool:
        # The vault's convention: a folder is one project unless its summary says otherwise.
        return self.kind != "collection"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FolderIndex:
    def __init__(self, engine: AsyncEngine, rrf_k: int = 60):
        self.engine = engine
        self.rrf_k = rrf_k

    async def hits(
        self,
        terms: str,
        qvec: list[float] | None,
        where: str,
        params: dict[str, Any],
    ) -> list[str]:
        usable = usable_sql(where)
        branches: dict[str, list[str]] = {}
        async with self.engine.begin() as conn:
            if terms.strip():
                rows = await conn.execute(
                    text(
                        f"""
                        WITH q AS (
                            SELECT CAST(replace(CAST(plainto_tsquery('simple', f_unaccent(:terms))
                                                     AS text), '&', '|') AS tsquery) AS tsq
                        )
                        SELECT f.path FROM folders f, q
                        WHERE f.tsv @@ q.tsq AND {usable}
                        ORDER BY ts_rank_cd(f.tsv, q.tsq) DESC, f.path
                        LIMIT :limit
                        """
                    ),
                    {**params, "terms": terms, "limit": BRANCH_LIMIT},
                )
                branches["lex"] = [r.path for r in rows]
            if qvec is not None:
                rows = await conn.execute(
                    text(
                        f"""
                        SELECT f.path FROM folders f
                        WHERE f.embedding IS NOT NULL AND {usable}
                        ORDER BY f.embedding <=> CAST(:qvec AS vector), f.path
                        LIMIT :limit
                        """
                    ),
                    {**params, "qvec": vector_literal(qvec), "limit": BRANCH_LIMIT},
                )
                branches["vec"] = [r.path for r in rows]
        return [path for path, _ in rrf(branches, k=self.rrf_k)[:HITS_LIMIT]]

    async def contexts(
        self, folders: list[str], where: str, params: dict[str, Any]
    ) -> dict[str, FolderContext]:
        if not folders:
            return {}
        async with self.engine.connect() as conn:
            members = await conn.execute(
                text(
                    f"SELECT n.folder, n.path, n.title FROM notes n "
                    f"WHERE n.folder = ANY(:folders) AND {where} ORDER BY n.folder, n.path"
                ),
                {**params, "folders": folders},
            )
            by_folder: dict[str, list[dict[str, str]]] = {}
            for r in members:
                by_folder.setdefault(r.folder, []).append({"path": r.path, "title": r.title})
            summaries = await conn.execute(
                text(
                    f"SELECT f.path, f.kind, f.summary FROM folders f "
                    f"WHERE f.path = ANY(:folders) AND {usable_sql(where)}"
                ),
                {**params, "folders": folders},
            )
            known = {r.path: (r.kind, r.summary) for r in summaries}
        return {
            path: FolderContext(path, *known.get(path, (None, None)), members=by_folder[path])
            for path in folders
            if path in by_folder
        }

    async def openings(
        self,
        folders: list[str],
        seen_notes: list[UUID],
        where: str,
        params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """The lowest-`ord` chunk of every member note not in `seen_notes`, by folder and path."""
        if not folders:
            return []
        sql = text(
            f"""
            SELECT * FROM (
                SELECT DISTINCT ON (c.note_id)
                       c.id, c.note_id, n.folder, n.path, n.title, c.heading_path, c.line_start,
                       c.line_end, c.text, c.chunk_hash, c.title_prefix
                FROM chunks c JOIN notes n ON n.id = c.note_id
                WHERE n.folder = ANY(:folders) AND NOT (c.note_id = ANY(:seen)) AND {where}
                ORDER BY c.note_id, c.ord
            ) o ORDER BY o.folder, o.path
            """
        )
        async with self.engine.connect() as conn:
            rows = await conn.execute(sql, {**params, "folders": folders, "seen": seen_notes})
            return [dict(r._mapping) for r in rows]
