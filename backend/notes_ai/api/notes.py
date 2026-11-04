"""Read-only note browsing for citations (§2.12). Writes go through `tools/`, never here."""

import asyncio

from fastapi import APIRouter
from sqlalchemy import text

from notes_ai.api.auth import Owner
from notes_ai.core.config import get_settings
from notes_ai.core.db import get_engine
from notes_ai.tools.read import list_notes_query
from notes_ai.vault.fs import VaultFS

router = APIRouter(tags=["notes"])

LIST_LIMIT = 200


def _vault() -> VaultFS:
    s = get_settings()
    return VaultFS(s.vault_root, s.exclude_globs, s.max_note_bytes)


@router.get("/notes")
async def list_notes(principal: Owner, folder: str | None = None, tag: str | None = None):
    """Indexed notes the client may see (same scope filter as retrieval)."""
    principal.client.require("read")
    scope = principal.client.scope.with_excludes(get_settings().exclude_globs)
    async with get_engine().connect() as conn:
        notes = await list_notes_query(conn, scope, folder=folder, tag=tag, limit=LIST_LIMIT)
    return {"notes": notes}


@router.get("/notes/{path:path}/versions")
async def note_versions(path: str, principal: Owner):
    """The change history of one note (the note before each change), newest first."""
    principal.client.require("read")
    scope = principal.client.scope.with_excludes(get_settings().exclude_globs)
    rel, _ = _vault().resolve(path, scope)
    async with get_engine().connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT change_id, note_path AS path, new_path, reason, content_hash, after_hash,
                       undone_by, created_at, octet_length(content) AS bytes
                FROM note_versions WHERE note_path = :p OR new_path = :p
                ORDER BY created_at DESC LIMIT 100
                """
            ),
            {"p": rel},
        )
        return {
            "versions": [
                {
                    **r._mapping,
                    "change_id": str(r.change_id),
                    "undone_by": str(r.undone_by) if r.undone_by else None,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]
        }


@router.get("/notes/{path:path}")
async def read_note(path: str, principal: Owner):
    """Content + hash of one note, through the path guard and the client's scope."""
    principal.client.require("read")
    scope = principal.client.scope.with_excludes(get_settings().exclude_globs)
    note = await asyncio.to_thread(_vault().read, path, scope)
    async with get_engine().connect() as conn:
        title = (
            await conn.execute(
                text("SELECT title FROM notes WHERE path = :p AND deleted_at IS NULL"),
                {"p": note.path},
            )
        ).scalar()
    return {
        "path": note.path,
        "title": title or note.path.rsplit("/", 1)[-1].removesuffix(".md"),
        "content": note.text,
        "content_hash": note.content_hash,
        "mtime": note.mtime.isoformat(),
    }
