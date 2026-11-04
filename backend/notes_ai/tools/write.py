"""Write tools (§2.5, §2.6): `create_note`, `edit_note`, `move_note`, `delete_note`, `undo_change`.

Each runs in two phases:
- `prepare` validates the arguments against the real file (path guard, scope, `base_hash`) and
  computes the preview the user approves (a diff, from → to, a content head). Nothing changes.
- `apply` runs in one transaction under a per-path advisory lock (which also serializes the api
  and mcp containers). It re-checks the policy and the grant (an approved approval bound to the
  same `args_hash`, or the owner acting directly), re-hashes the file against the hash the
  proposal was made from, snapshots the old bytes into `note_versions`, does the filesystem op,
  queues re-indexing, and appends to `audit_log`. A hash mismatch is `conflict` (the approval, if
  any, becomes `stale`). Every attempt is audited, including denied and conflicting ones.

Write tools are never retried blindly: idempotency comes from `base_hash` and `exists` checks.
A run resumed after a restart (§2.7) may replay a write it had already applied: `apply` finds the
change by (run_id, args_hash) in `note_versions` and returns it again instead of failing with
`exists`/`conflict` (audited as `deduped`).
"""

import asyncio
import difflib
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import args_hash, sha256_bytes
from notes_ai.core.ids import uuid7
from notes_ai.ingest import queue
from notes_ai.ingest.state import VAULT_GUARD
from notes_ai.policy import check
from notes_ai.tools.base import Grant, Proposal, ToolContext
from notes_ai.vault import guard
from notes_ai.vault.fs import NoteFile

PREVIEW_CHARS = 4000
DIFF_MAX_CHARS = 64_000
HASH_FIELD = Field(pattern=r"^[0-9a-f]{64}$", description="content_hash from read_note.")


class CreateNoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(description="New vault-relative path ending in .md, e.g. 'Ideas/Game.md'.")
    content: str = Field(max_length=1_000_000, description="The full Markdown body.")
    frontmatter: dict[str, Any] | None = Field(
        default=None, description="Optional YAML frontmatter fields."
    )


class FindReplace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    find: str = Field(min_length=1, description="Exact text to replace; must occur exactly once.")
    replace: str


class EditNoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    base_hash: str = HASH_FIELD
    new_content: str | None = Field(
        default=None, max_length=1_000_000, description="The complete new note text."
    )
    patch: list[FindReplace] | None = Field(
        default=None, max_length=50, description="Or: exact find/replace pairs."
    )

    @model_validator(mode="after")
    def _one_mode(self) -> "EditNoteArgs":
        if (self.new_content is None) == (not self.patch):
            raise ValueError("give exactly one of new_content or patch")
        return self


class MoveNoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    new_path: str = Field(description="Target path; must not exist.")


class DeleteNoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    base_hash: str = HASH_FIELD


class UndoChangeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    change_id: UUID


# -- helpers ----------------------------------------------------------------------------------


def _conflict(path: str, current: str | None) -> NotesAIError:
    where = f"current hash {current}" if current else "it no longer exists"
    return NotesAIError(
        ErrorCode.CONFLICT,
        f"{path} changed since it was read ({where}). Read it again and re-propose the change.",
    )


def render_create(args: dict[str, Any]) -> bytes:
    body = args["content"]
    if args.get("frontmatter"):
        front = yaml.safe_dump(args["frontmatter"], allow_unicode=True, sort_keys=False)
        body = f"---\n{front}---\n\n{body}"
    if body and not body.endswith("\n"):
        body += "\n"
    return body.encode("utf-8")


def compute_edit(current: str, args: dict[str, Any]) -> str:
    if args.get("new_content") is not None:
        return args["new_content"]
    out = current
    for i, pair in enumerate(args.get("patch") or [], start=1):
        count = out.count(pair["find"])
        if count != 1:
            raise NotesAIError(
                ErrorCode.INVALID_ARGS,
                f"patch {i}: 'find' text occurs {count} times; it must match exactly once",
            )
        out = out.replace(pair["find"], pair["replace"], 1)
    return out


def unified_diff(path: str, before: str, after: str) -> tuple[str, int, int]:
    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
    added = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
    removed = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
    diff = "".join(x if x.endswith("\n") else x + "\n" for x in lines)
    if len(diff) > DIFF_MAX_CHARS:
        diff = diff[:DIFF_MAX_CHARS] + "\n… (diff truncated)\n"
    return diff, added, removed


def _head(text_: str) -> dict[str, Any]:
    return {"content": text_[:PREVIEW_CHARS], "truncated": len(text_) > PREVIEW_CHARS}


async def _read(ctx: ToolContext, path: str) -> NoteFile:
    return await asyncio.to_thread(ctx.vault.read, path, ctx.scope)


async def _read_or_none(ctx: ToolContext, path: str) -> NoteFile | None:
    try:
        return await _read(ctx, path)
    except NotesAIError as exc:
        if exc.code == ErrorCode.NOT_FOUND:
            return None
        raise


async def _exists(ctx: ToolContext, path: str) -> bool:
    return await asyncio.to_thread(ctx.vault.stat, path, ctx.scope) is not None


def _proposal(
    tool: str, tier: str, args: dict[str, Any], paths: list[str], preview: dict[str, Any],
    expected: str | None,
) -> Proposal:  # fmt: skip
    # tier, paths and expected_hash ride along so an approved proposal is rebuilt exactly.
    preview = {"tool": tool, **preview, "tier": tier, "paths": paths, "expected_hash": expected}
    return Proposal(tool, tier, args, args_hash(tool, args), paths, preview, expected)  # type: ignore[arg-type]


async def load_change(conn: AsyncConnection, change_id: UUID, *, lock: bool = False) -> Any:
    return (
        await conn.execute(
            text(
                "SELECT change_id, note_path, new_path, content, content_hash, after_hash, "
                "reason, trash_item_id, undone_by, created_at FROM note_versions "
                f"WHERE change_id = :id{' FOR UPDATE' if lock else ''}"
            ),
            {"id": change_id},
        )
    ).first()


# -- prepare ----------------------------------------------------------------------------------


async def prepare_create(ctx: ToolContext, a: CreateNoteArgs) -> Proposal:
    rel, _ = ctx.vault.resolve(a.path, ctx.scope)
    if await _exists(ctx, rel):
        raise NotesAIError(ErrorCode.EXISTS, f"{rel}: a note already exists here")
    args = {**a.model_dump(mode="json", exclude_none=True), "path": rel}
    data = render_create(args)
    if len(data) > ctx.vault.max_note_bytes:
        raise NotesAIError(ErrorCode.TOO_LARGE, f"{rel}: content exceeds the note size limit")
    preview = {"path": rel, "bytes": len(data), **_head(data.decode("utf-8"))}
    return _proposal("create_note", "create", args, [rel], preview, None)


async def prepare_edit(ctx: ToolContext, a: EditNoteArgs) -> Proposal:
    note = await _read(ctx, a.path)
    if note.content_hash != a.base_hash:
        raise _conflict(note.path, note.content_hash)
    args = {**a.model_dump(mode="json", exclude_none=True), "path": note.path}
    after = compute_edit(note.text, args)
    if after == note.text:
        raise NotesAIError(ErrorCode.INVALID_ARGS, "the edit doesn't change the note")
    after_bytes = after.encode("utf-8")
    if len(after_bytes) > ctx.vault.max_note_bytes:
        raise NotesAIError(ErrorCode.TOO_LARGE, f"{note.path}: result exceeds the note size limit")
    diff, added, removed = unified_diff(note.path, note.text, after)
    preview = {
        "path": note.path,
        "diff": diff,
        "added": added,
        "removed": removed,
        "after_hash": sha256_bytes(after_bytes),
    }
    return _proposal("edit_note", "modify", args, [note.path], preview, note.content_hash)


async def backlinks(conn: AsyncConnection, ctx: ToolContext, path: str) -> list[str]:
    rows = await conn.execute(
        text(
            """
            SELECT DISTINCT n.path FROM note_links l JOIN notes n ON n.id = l.src_note_id
            WHERE n.deleted_at IS NULL AND n.path <> :p
              AND l.dst_note_id = (SELECT id FROM notes WHERE path = :p AND deleted_at IS NULL)
            ORDER BY n.path LIMIT 100
            """
        ),
        {"p": path},
    )
    return [r.path for r in rows if ctx.scope.allows(r.path)]


async def prepare_move(ctx: ToolContext, a: MoveNoteArgs) -> Proposal:
    note = await _read(ctx, a.path)
    new_rel, _ = ctx.vault.resolve(a.new_path, ctx.scope)
    if new_rel == note.path:
        raise NotesAIError(ErrorCode.INVALID_ARGS, "new_path is the same as path")
    if await _exists(ctx, new_rel):
        raise NotesAIError(ErrorCode.EXISTS, f"{new_rel}: a note already exists here")
    async with ctx.engine.connect() as conn:
        links = await backlinks(conn, ctx, note.path)
    args = {"path": note.path, "new_path": new_rel}
    preview = {"path": note.path, "new_path": new_rel, "backlinks": links}
    return _proposal("move_note", "modify", args, [note.path, new_rel], preview, note.content_hash)


async def prepare_delete(ctx: ToolContext, a: DeleteNoteArgs) -> Proposal:
    note = await _read(ctx, a.path)
    if note.content_hash != a.base_hash:
        raise _conflict(note.path, note.content_hash)
    args = {"path": note.path, "base_hash": a.base_hash}
    preview = {
        "path": note.path,
        "bytes": note.size,
        "lines": len(note.text.splitlines()),
        **_head(note.text),
    }
    return _proposal("delete_note", "destructive", args, [note.path], preview, note.content_hash)


async def prepare_undo(ctx: ToolContext, a: UndoChangeArgs) -> Proposal:
    async with ctx.engine.connect() as conn:
        change = await load_change(conn, a.change_id)
        trash = await _trash_item(conn, change.trash_item_id) if change else None
    if change is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "no change with this id")
    _undoable(change)
    args = {"change_id": str(a.change_id)}
    reason = change.reason
    base = {"change_id": str(change.change_id), "reason": reason, "path": change.note_path}
    if reason == "create":
        cur = await _read_or_none(ctx, change.note_path)
        if cur is None or cur.content_hash != change.after_hash:
            raise _conflict(change.note_path, cur.content_hash if cur else None)
        preview = {**base, "action": "trash", **_head(cur.text)}
        return _proposal("undo_change", "destructive", args, [cur.path], preview, cur.content_hash)
    if reason == "edit":
        cur = await _read_or_none(ctx, change.note_path)
        if cur is None or cur.content_hash != change.after_hash:
            raise _conflict(change.note_path, cur.content_hash if cur else None)
        before = bytes(change.content).decode("utf-8", errors="replace")
        diff, added, removed = unified_diff(cur.path, cur.text, before)
        preview = {**base, "action": "restore", "diff": diff, "added": added, "removed": removed}
        return _proposal("undo_change", "modify", args, [cur.path], preview, cur.content_hash)
    if reason == "move":
        cur = await _read_or_none(ctx, change.new_path)
        if cur is None or cur.content_hash != change.after_hash:
            raise _conflict(change.new_path, cur.content_hash if cur else None)
        ctx.vault.resolve(change.note_path, ctx.scope)
        if await _exists(ctx, change.note_path):
            raise NotesAIError(ErrorCode.EXISTS, f"{change.note_path}: a note exists there now")
        preview = {**base, "action": "move", "path": change.new_path, "new_path": change.note_path}
        return _proposal(
            "undo_change", "modify", args, [change.new_path, change.note_path], preview,
            cur.content_hash,
        )  # fmt: skip
    # delete: restore from the trash
    if trash is None or trash.restored_at is not None or trash.purged_at is not None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "the deleted note is no longer in the trash")
    ctx.vault.resolve(change.note_path, ctx.scope)
    before = bytes(change.content).decode("utf-8", errors="replace")
    preview = {**base, "action": "restore", **_head(before)}
    return _proposal("undo_change", "modify", args, [change.note_path], preview, None)


def _undoable(change: Any) -> None:
    if change.reason == "undo":
        raise NotesAIError(ErrorCode.INVALID_ARGS, "an undo can't itself be undone")
    if change.undone_by is not None:
        raise NotesAIError(ErrorCode.CONFLICT, "this change was already undone")


async def _trash_item(conn: AsyncConnection, trash_id: UUID | None) -> Any:
    if trash_id is None:
        return None
    return (
        await conn.execute(
            text(
                "SELECT id, original_path, trash_path, content_hash, restored_at, purged_at "
                "FROM trash_items WHERE id = :id"
            ),
            {"id": trash_id},
        )
    ).first()


ARGS: dict[str, type[BaseModel]] = {
    "create_note": CreateNoteArgs,
    "edit_note": EditNoteArgs,
    "move_note": MoveNoteArgs,
    "delete_note": DeleteNoteArgs,
    "undo_change": UndoChangeArgs,
}
_PREPARE: dict[str, Callable[[ToolContext, Any], Awaitable[Proposal]]] = {
    "create_note": prepare_create,
    "edit_note": prepare_edit,
    "move_note": prepare_move,
    "delete_note": prepare_delete,
    "undo_change": prepare_undo,
}


async def prepare(ctx: ToolContext, tool: str, args: BaseModel) -> Proposal:
    return await _PREPARE[tool](ctx, args)


def proposal_from_approval(row: Any) -> Proposal:
    """Rebuild the approved proposal from its `approvals` row (args, hash and preview as shown)."""
    preview = dict(row.preview)
    tier = "destructive" if row.tool == "delete_note" else preview["tier"]
    return Proposal(
        row.tool, tier, dict(row.args), row.args_hash, list(preview["paths"]), preview,
        preview.get("expected_hash"),
    )  # fmt: skip


# -- apply ------------------------------------------------------------------------------------


class _Outcome:
    def __init__(self, data: dict[str, Any], before: str | None, after: str | None, path: str):
        self.data, self.before, self.after, self.path = data, before, after, path


async def apply(ctx: ToolContext, proposal: Proposal, grant: Grant | None = None) -> dict[str, Any]:
    """Apply a prepared write. Raises `forbidden` without the required grant, `conflict` if the
    file changed since the proposal. Every outcome is audited."""
    decision = check.decide(ctx.client, proposal.tier, proposal.paths, ctx.settings)
    approval_id: UUID | None = None
    approver: UUID | None = None
    failure: NotesAIError | None = None
    outcome: _Outcome | None = None
    async with ctx.engine.begin() as conn:
        for path in sorted(set(proposal.paths)):
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"path:{path}"}
            )
        if (replayed := await _applied_in_run(conn, ctx, proposal.args_hash)) is not None:
            await audit(
                conn, ctx, action=proposal.tool, target_path=replayed["path"],
                args_hash_=proposal.args_hash, outcome="deduped",
            )  # fmt: skip
            return replayed
        try:
            if decision.outcome == "deny":
                raise NotesAIError(ErrorCode.FORBIDDEN, decision.reason)
            if decision.outcome == "approve":
                approval_id, approver = await _check_grant(conn, ctx, proposal, grant)
            await _writes_enabled(conn, ctx)
            async with conn.begin_nested():
                outcome = await _APPLY[proposal.tool](conn, ctx, proposal, approval_id)
                await conn.execute(
                    text("UPDATE note_versions SET args_hash = :ah WHERE change_id = :id"),
                    {"ah": proposal.args_hash, "id": outcome.data["change_id"]},
                )
        except NotesAIError as exc:
            failure = exc
            if exc.code == ErrorCode.CONFLICT and approval_id is not None:
                await conn.execute(
                    text("UPDATE approvals SET status = 'stale' WHERE id = :id"),
                    {"id": approval_id},
                )
        await audit(
            conn,
            ctx,
            action=proposal.tool,
            target_path=outcome.path if outcome else next(iter(proposal.paths), None),
            args_hash_=proposal.args_hash,
            before_hash=outcome.before if outcome else proposal.expected_hash,
            after_hash=outcome.after if outcome else None,
            approval_id=approval_id or (grant.approval_id if grant else None),
            approved_by=approver,
            outcome=_audit_outcome(failure),
        )
    if failure is not None:
        raise failure
    assert outcome is not None
    return outcome.data


def replay_key(tool: str, canonical: dict[str, Any]) -> str:
    """The args_hash `prepare` will give these arguments (paths normalized), so a replayed call
    can be recognized before `prepare` fails it with `exists` or `conflict`."""
    args = dict(canonical)
    for key in ("path", "new_path"):
        if isinstance(args.get(key), str):
            args[key] = guard.normalize(args[key])
    return args_hash(tool, args)


async def replayed(ctx: ToolContext, tool: str, canonical: dict[str, Any]) -> dict[str, Any] | None:
    """What this run already got for this exact write (a resumed run re-running a tool call)."""
    if ctx.run_id is None:
        return None
    try:
        key = replay_key(tool, canonical)
    except NotesAIError:
        return None
    async with ctx.engine.connect() as conn:
        return await _applied_in_run(conn, ctx, key)


async def _applied_in_run(
    conn: AsyncConnection, ctx: ToolContext, ah: str
) -> dict[str, Any] | None:
    """The result of this exact write if this run already applied it (a resumed run)."""
    if ctx.run_id is None:
        return None
    row = (
        await conn.execute(
            text(
                """
                SELECT v.change_id, v.note_path, v.reason, v.new_path, v.after_hash,
                       v.trash_item_id, u.change_id AS undone
                FROM note_versions v
                LEFT JOIN note_versions u ON u.undone_by = v.change_id
                WHERE v.run_id = :rid AND v.args_hash = :ah
                ORDER BY v.created_at DESC LIMIT 1
                """
            ),
            {"rid": ctx.run_id, "ah": ah},
        )
    ).first()
    if row is None:
        return None
    data: dict[str, Any] = {"path": row.note_path, "change_id": str(row.change_id)}
    if row.new_path:
        data["new_path"] = row.new_path
    if row.trash_item_id is not None:
        data["trashed"] = True
    elif row.after_hash:
        data["content_hash"] = row.after_hash
    if row.undone is not None:
        data["undone"] = str(row.undone)
    return {**data, "deduped": True}


def _audit_outcome(failure: NotesAIError | None) -> str:
    if failure is None:
        return "applied"
    if failure.code == ErrorCode.FORBIDDEN:
        return "denied"
    if failure.code == ErrorCode.CONFLICT:
        return "conflict"
    return f"error:{failure.code.value}"


async def audit(
    conn: AsyncConnection,
    ctx: ToolContext,
    *,
    action: str,
    outcome: str,
    target_path: str | None = None,
    args_hash_: str | None = None,
    before_hash: str | None = None,
    after_hash: str | None = None,
    approval_id: UUID | None = None,
    approved_by: UUID | None = None,
) -> None:
    await conn.execute(
        text(
            """
            INSERT INTO audit_log (actor_client_id, session_id, run_id, action, target_path,
                                   args_hash, before_hash, after_hash, approval_id,
                                   approved_by_client_id, outcome)
            VALUES (:actor, :sid, :rid, :action, :target, :ah, :before, :after, :aid,
                    :approver, :outcome)
            """
        ),
        {
            "actor": ctx.client.id,
            "sid": ctx.session_id,
            "rid": ctx.run_id,
            "action": action,
            "target": target_path,
            "ah": args_hash_,
            "before": before_hash,
            "after": after_hash,
            "aid": approval_id,
            "approver": approved_by,
            "outcome": outcome,
        },
    )


async def _check_grant(
    conn: AsyncConnection, ctx: ToolContext, proposal: Proposal, grant: Grant | None
) -> tuple[UUID | None, UUID | None]:
    """The proposal needs approval: return (approval_id, approver) or raise `forbidden`."""
    if grant is None:
        raise NotesAIError(ErrorCode.FORBIDDEN, f"{proposal.tool} needs approval")
    if grant.approval_id is None:
        if not grant.direct or "approve" not in ctx.client.scopes:
            raise NotesAIError(ErrorCode.FORBIDDEN, f"{proposal.tool} needs approval")
        return None, ctx.client.id
    row = (
        await conn.execute(
            text(
                "SELECT id, tool, args, args_hash, status, decided_by_client FROM approvals "
                "WHERE id = :id FOR UPDATE"
            ),
            {"id": grant.approval_id},
        )
    ).first()
    if row is None or row.status != "approved":
        raise NotesAIError(ErrorCode.FORBIDDEN, f"{proposal.tool}: approval is not approved")
    # The approval binds exact arguments: what runs must hash to what the user saw.
    if (
        row.tool != proposal.tool
        or row.args_hash != proposal.args_hash
        or args_hash(row.tool, row.args) != row.args_hash
    ):
        raise NotesAIError(ErrorCode.FORBIDDEN, f"{proposal.tool}: arguments differ from approval")
    return row.id, row.decided_by_client


async def writes_disabled_reason(conn: AsyncConnection, ctx: ToolContext) -> str | None:
    if not await asyncio.to_thread(ctx.vault.root_ok):
        return "the vault is not mounted or not readable"
    held = (
        await conn.execute(text("SELECT 1 FROM service_state WHERE key = :k"), {"k": VAULT_GUARD})
    ).first()
    if held is not None:
        return "many notes vanished at once; the ingest guard is holding deletes"
    return None


async def _writes_enabled(conn: AsyncConnection, ctx: ToolContext) -> None:
    if reason := await writes_disabled_reason(conn, ctx):
        raise NotesAIError(ErrorCode.FORBIDDEN, f"writes are disabled: {reason}")


async def _version(
    conn: AsyncConnection,
    ctx: ToolContext,
    *,
    reason: str,
    path: str,
    content: bytes,
    content_hash: str,
    after_hash: str | None,
    approval_id: UUID | None,
    new_path: str | None = None,
    trash_item_id: UUID | None = None,
) -> UUID:
    change_id = uuid7()
    await conn.execute(
        text(
            """
            INSERT INTO note_versions (change_id, note_path, content, content_hash, reason,
                                       run_id, client_id, after_hash, new_path, trash_item_id,
                                       approval_id, session_id)
            VALUES (:id, :path, :content, :hash, :reason, :rid, :cid, :after, :new_path,
                    :trash, :aid, :sid)
            """
        ),
        {
            "id": change_id,
            "path": path,
            "content": content,
            "hash": content_hash,
            "reason": reason,
            "rid": ctx.run_id,
            "cid": ctx.client.id,
            "after": after_hash,
            "new_path": new_path,
            "trash": trash_item_id,
            "aid": approval_id,
            "sid": ctx.session_id,
        },
    )
    return change_id


async def _trash(conn: AsyncConnection, ctx: ToolContext, note: NoteFile) -> UUID:
    trash_rel = await asyncio.to_thread(ctx.vault.trash, note.path, ctx.scope)
    trash_id = uuid7()
    await conn.execute(
        text(
            "INSERT INTO trash_items (id, original_path, trash_path, content_hash, deleted_by_run) "
            "VALUES (:id, :path, :trash, :hash, :rid)"
        ),
        {
            "id": trash_id,
            "path": note.path,
            "trash": trash_rel,
            "hash": note.content_hash,
            "rid": ctx.run_id,
        },
    )
    return trash_id


async def _reindex(conn: AsyncConnection, ctx: ToolContext, *, added=(), removed=()) -> None:
    """Queue ingest for touched paths, like the watcher would (no reliance on inotify)."""
    for path in added:
        await queue.enqueue(conn, path, "event")
    for path in removed:
        # Held for the move window so a rename's other half can claim the note id.
        await queue.enqueue(conn, path, "delete", ctx.settings.move_window)


async def _current(ctx: ToolContext, path: str, expected: str | None) -> NoteFile:
    cur = await _read_or_none(ctx, path)
    if cur is None or cur.content_hash != expected:
        raise _conflict(path, cur.content_hash if cur else None)
    return cur


async def _apply_create(conn, ctx: ToolContext, p: Proposal, approval_id) -> _Outcome:
    data = render_create(p.args)
    note = await asyncio.to_thread(ctx.vault.create, p.args["path"], data, ctx.scope)
    change_id = await _version(
        conn, ctx, reason="create", path=note.path, content=data, content_hash=note.content_hash,
        after_hash=note.content_hash, approval_id=approval_id,
    )  # fmt: skip
    await _reindex(conn, ctx, added=[note.path])
    data_ = {"path": note.path, "change_id": str(change_id), "content_hash": note.content_hash}
    return _Outcome(data_, None, note.content_hash, note.path)


async def _apply_edit(conn, ctx: ToolContext, p: Proposal, approval_id) -> _Outcome:
    cur = await _current(ctx, p.args["path"], p.expected_hash)
    after = compute_edit(cur.text, p.args).encode("utf-8")
    after_hash = sha256_bytes(after)
    change_id = await _version(
        conn, ctx, reason="edit", path=cur.path, content=cur.data, content_hash=cur.content_hash,
        after_hash=after_hash, approval_id=approval_id,
    )  # fmt: skip
    await asyncio.to_thread(ctx.vault.write, cur.path, after, ctx.scope)
    await _reindex(conn, ctx, added=[cur.path])
    data = {"path": cur.path, "change_id": str(change_id), "content_hash": after_hash}
    return _Outcome(data, cur.content_hash, after_hash, cur.path)


async def _apply_move(conn, ctx: ToolContext, p: Proposal, approval_id) -> _Outcome:
    cur = await _current(ctx, p.args["path"], p.expected_hash)
    new_path = p.args["new_path"]
    change_id = await _version(
        conn, ctx, reason="move", path=cur.path, content=cur.data, content_hash=cur.content_hash,
        after_hash=cur.content_hash, approval_id=approval_id, new_path=new_path,
    )  # fmt: skip
    await asyncio.to_thread(ctx.vault.move, cur.path, new_path, ctx.scope)
    await _reindex(conn, ctx, added=[new_path], removed=[cur.path])
    data = {
        "path": cur.path,
        "new_path": new_path,
        "change_id": str(change_id),
        "content_hash": cur.content_hash,
    }
    return _Outcome(data, cur.content_hash, cur.content_hash, cur.path)


async def _apply_delete(conn, ctx: ToolContext, p: Proposal, approval_id) -> _Outcome:
    cur = await _current(ctx, p.args["path"], p.expected_hash)
    trash_id = await _trash(conn, ctx, cur)
    change_id = await _version(
        conn, ctx, reason="delete", path=cur.path, content=cur.data,
        content_hash=cur.content_hash, after_hash=None, approval_id=approval_id,
        trash_item_id=trash_id,
    )  # fmt: skip
    await _reindex(conn, ctx, removed=[cur.path])
    data = {"path": cur.path, "change_id": str(change_id), "trashed": True}
    return _Outcome(data, cur.content_hash, None, cur.path)


async def _apply_undo(conn, ctx: ToolContext, p: Proposal, approval_id) -> _Outcome:
    change = await load_change(conn, UUID(p.args["change_id"]), lock=True)
    if change is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "no change with this id")
    _undoable(change)
    common = {"approval_id": approval_id, "reason": "undo"}
    if change.reason == "create":
        cur = await _current(ctx, change.note_path, change.after_hash)
        trash_id = await _trash(conn, ctx, cur)
        undo_id = await _version(
            conn, ctx, path=cur.path, content=cur.data, content_hash=cur.content_hash,
            after_hash=None, trash_item_id=trash_id, **common,
        )  # fmt: skip
        await _reindex(conn, ctx, removed=[cur.path])
        out = _Outcome({"path": cur.path, "trashed": True}, cur.content_hash, None, cur.path)
    elif change.reason == "edit":
        cur = await _current(ctx, change.note_path, change.after_hash)
        restored = bytes(change.content)
        undo_id = await _version(
            conn, ctx, path=cur.path, content=cur.data, content_hash=cur.content_hash,
            after_hash=change.content_hash, **common,
        )  # fmt: skip
        await asyncio.to_thread(ctx.vault.write, cur.path, restored, ctx.scope)
        await _reindex(conn, ctx, added=[cur.path])
        out = _Outcome({"path": cur.path}, cur.content_hash, change.content_hash, cur.path)
    elif change.reason == "move":
        cur = await _current(ctx, change.new_path, change.after_hash)
        undo_id = await _version(
            conn, ctx, path=cur.path, content=cur.data, content_hash=cur.content_hash,
            after_hash=cur.content_hash, new_path=change.note_path, **common,
        )  # fmt: skip
        await asyncio.to_thread(ctx.vault.move, cur.path, change.note_path, ctx.scope)
        await _reindex(conn, ctx, added=[change.note_path], removed=[cur.path])
        data = {"path": cur.path, "new_path": change.note_path}
        out = _Outcome(data, cur.content_hash, cur.content_hash, cur.path)
    else:  # delete
        trash = await _trash_item(conn, change.trash_item_id)
        if trash is None or trash.restored_at is not None or trash.purged_at is not None:
            raise NotesAIError(ErrorCode.NOT_FOUND, "the deleted note is no longer in the trash")
        final = await asyncio.to_thread(
            ctx.vault.restore, trash.trash_path, change.note_path, ctx.scope
        )
        await conn.execute(
            text("UPDATE trash_items SET restored_at = now() WHERE id = :id"), {"id": trash.id}
        )
        undo_id = await _version(
            conn, ctx, path=final, content=bytes(change.content),
            content_hash=change.content_hash, after_hash=change.content_hash, **common,
        )  # fmt: skip
        await _reindex(conn, ctx, added=[final])
        out = _Outcome({"path": final, "restored": True}, None, change.content_hash, final)
    await conn.execute(
        text("UPDATE note_versions SET undone_by = :undo WHERE change_id = :id"),
        {"undo": undo_id, "id": change.change_id},
    )
    # An undone change means its run didn't resolve the task (§3.2 online `resolved`).
    await conn.execute(
        text(
            "UPDATE runs SET resolved = false WHERE id = "
            "(SELECT run_id FROM note_versions WHERE change_id = :id) "
            "AND started_at > now() - interval '24 hours'"
        ),
        {"id": change.change_id},
    )
    out.data = {**out.data, "undone": str(change.change_id), "change_id": str(undo_id)}
    return out


_APPLY: dict[str, Callable[..., Awaitable[_Outcome]]] = {
    "create_note": _apply_create,
    "edit_note": _apply_edit,
    "move_note": _apply_move,
    "delete_note": _apply_delete,
    "undo_change": _apply_undo,
}


def change_summary(tool: str, data: dict[str, Any]) -> dict[str, Any]:
    """What the UI shows for an applied change (with its undo button)."""
    out = {"tool": tool, "change_id": data.get("change_id"), "path": data.get("path")}
    if data.get("new_path"):
        out["new_path"] = data["new_path"]
    if tool == "undo_change":
        out["undone"] = data.get("undone")
    return out
