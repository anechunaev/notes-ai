"""Read tier: `search_notes`, `read_note`, `list_notes` (§2.5). All of them filter by the caller's
scope; `read_note` goes through the path guard like every write does."""

import asyncio
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.policy.scope import Scope
from notes_ai.rag.search import SearchFilters, build_where
from notes_ai.tools.base import ToolContext

LIST_MAX = 100
READ_MAX_LINES = 400


class SearchNotesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=500, description="What to look for.")
    folder: str | None = Field(default=None, description="Only notes under this folder.")
    tag: str | None = Field(default=None, description="Only notes with this tag.")
    k: int = Field(default=8, ge=1, le=20, description="How many passages to return.")


class ReadNoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(description="Vault-relative path, e.g. 'Lists/Shopping.md'.")
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)


class ListNotesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder: str | None = Field(default=None, description="Only notes under this folder.")
    tag: str | None = None
    sort: Literal["path", "modified"] = "path"
    limit: int = Field(default=50, ge=1, le=LIST_MAX)


async def search_notes(ctx: ToolContext, args: SearchNotesArgs) -> dict[str, Any]:
    filters = SearchFilters(folder=args.folder, tags=(args.tag,) if args.tag else ())
    result = await ctx.searcher.search(args.query, ctx.scope, filters, k=args.k)
    return {
        "chunks": [c.to_dict() for c in result.chunks],
        "degraded": list(result.degraded),
    }


async def note_chunks(conn: AsyncConnection, path: str, content_hash: str) -> list[dict[str, Any]]:
    """The indexed chunks of a note, as evidence, if the index matches these exact bytes (else the
    line ranges could point at the wrong text)."""
    rows = await conn.execute(
        text(
            """
            SELECT c.id, c.note_id, n.path, n.title, c.heading_path, c.line_start, c.line_end,
                   c.text, c.chunk_hash
            FROM chunks c JOIN notes n ON n.id = c.note_id
            WHERE n.path = :path AND n.deleted_at IS NULL AND n.content_hash = :hash
            ORDER BY c.ord
            """
        ),
        {"path": path, "hash": content_hash},
    )
    return [
        {
            "chunk_id": str(r.id),
            "note_id": str(r.note_id),
            "path": r.path,
            "title": r.title,
            "heading_path": list(r.heading_path),
            "line_start": r.line_start,
            "line_end": r.line_end,
            "text": r.text,
            "score": 0.0,
            "chunk_hash": r.chunk_hash,
            "via": "read",
        }
        for r in rows
    ]


async def read_note(ctx: ToolContext, args: ReadNoteArgs) -> dict[str, Any]:
    note = await asyncio.to_thread(ctx.vault.read, args.path, ctx.scope)
    lines = note.text.splitlines()
    start = args.line_start or 1
    end = min(args.line_end or len(lines), len(lines), start + READ_MAX_LINES - 1)
    async with ctx.engine.connect() as conn:
        chunks = await note_chunks(conn, note.path, note.content_hash)
    if args.line_start or args.line_end:
        chunks = [c for c in chunks if c["line_end"] >= start and c["line_start"] <= end]
    return {
        "path": note.path,
        "content_hash": note.content_hash,
        "total_lines": len(lines),
        "line_start": start,
        "line_end": end,
        "lines": lines[start - 1 : end],
        "chunks": chunks,
    }


async def list_notes_query(
    conn: AsyncConnection,
    scope: Scope,
    *,
    folder: str | None = None,
    tag: str | None = None,
    sort: str = "path",
    limit: int = LIST_MAX,
) -> list[dict[str, Any]]:
    """Indexed notes the scope may see (the same filter retrieval uses)."""
    where, params = build_where(scope, SearchFilters(folder=folder, tags=(tag,) if tag else ()))
    order = "n.mtime DESC, n.path" if sort == "modified" else "n.path"
    rows = await conn.execute(
        text(
            f"""
            SELECT n.path, n.title, n.mtime, n.size_bytes FROM notes n
            WHERE {where} ORDER BY {order} LIMIT :limit
            """
        ),
        {**params, "limit": limit},
    )
    return [{**r._mapping, "mtime": r.mtime.isoformat()} for r in rows]


async def list_notes(ctx: ToolContext, args: ListNotesArgs) -> dict[str, Any]:
    async with ctx.engine.connect() as conn:
        notes = await list_notes_query(
            conn, ctx.scope, folder=args.folder, tag=args.tag, sort=args.sort, limit=args.limit
        )
    return {"notes": notes}
