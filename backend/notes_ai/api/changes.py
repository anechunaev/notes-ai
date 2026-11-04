"""Change history (§2.12): the Activity feed, undo, and the trash.

Undo from here is the owner acting directly: the click is the approval (`Grant(direct=True)`), and
it still goes through `tools/write.py` (path guard, policy, hash check, snapshot, audit).
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import text

from notes_ai.api.auth import Owner
from notes_ai.core.config import get_settings
from notes_ai.core.db import get_engine
from notes_ai.tools import write
from notes_ai.tools.base import Grant, ToolContext
from notes_ai.vault.fs import VaultFS

router = APIRouter(tags=["changes"])

PAGE_MAX = 200


def _row(r: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in r._mapping.items():
        if isinstance(value, UUID):
            value = str(value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        out[key] = value
    return out


def tool_context(principal_client) -> ToolContext:
    s = get_settings()
    vault = VaultFS(s.vault_root, s.exclude_globs, s.max_note_bytes)
    return ToolContext(get_engine(), vault, s, principal_client)


@router.get("/changes")
async def list_changes(principal: Owner, limit: int = 50, before: datetime | None = None):
    """Applied changes, newest first, with whether (and by which change) each was undone."""
    principal.client.require("read")
    scope = principal.client.scope.with_excludes(get_settings().exclude_globs)
    async with get_engine().connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT v.change_id, v.note_path AS path, v.new_path, v.reason, v.content_hash,
                       v.after_hash, v.run_id, v.session_id, v.approval_id, v.undone_by,
                       v.created_at, octet_length(v.content) AS bytes,
                       c.name AS client_name, c.kind AS client_kind
                FROM note_versions v LEFT JOIN clients c ON c.id = v.client_id
                WHERE CAST(:before AS timestamptz) IS NULL OR v.created_at < :before
                ORDER BY v.created_at DESC, v.change_id DESC
                LIMIT :limit
                """
            ),
            {"before": before, "limit": max(1, min(limit, PAGE_MAX))},
        )
        changes = [
            _row(r)
            for r in rows
            if scope.allows(r.path) and (r.new_path is None or scope.allows(r.new_path))
        ]
    return {"changes": changes}


@router.post("/changes/{change_id}/undo")
async def undo_change(change_id: UUID, principal: Owner):
    ctx = tool_context(principal.client)
    proposal = await write.prepare(ctx, "undo_change", write.UndoChangeArgs(change_id=change_id))
    data = await write.apply(ctx, proposal, Grant(direct=True))
    return {"result": data, "change": write.change_summary("undo_change", data)}


@router.get("/trash")
async def list_trash(principal: Owner):
    principal.client.require("read")
    scope = principal.client.scope.with_excludes(get_settings().exclude_globs)
    async with get_engine().connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT t.id, t.original_path, t.content_hash, t.created_at,
                       (SELECT change_id FROM note_versions v WHERE v.trash_item_id = t.id
                        ORDER BY created_at LIMIT 1) AS change_id
                FROM trash_items t
                WHERE t.restored_at IS NULL AND t.purged_at IS NULL
                ORDER BY t.created_at DESC LIMIT 500
                """
            )
        )
        return {"trash": [_row(r) for r in rows if scope.allows(r.original_path)]}
