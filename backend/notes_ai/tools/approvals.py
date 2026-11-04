"""Approval rows (§2.3, §2.10): requested by a gated tool call, decided by a client with the
`approve` scope (web UI, MCP `resolve_approval` or elicitation), expired by the sweep. An agent
run's approval resumes the run; a run-less one (a raw MCP call) is applied by the decider.

Each state change is audited and published as a session event in the same transaction.
"""

import json
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.policy.clients import Client
from notes_ai.sessions import store
from notes_ai.tools.base import Proposal

COLUMNS = (
    "id, run_id, session_id, tool, args, args_hash, preview, status, requested_by_client, "
    "decided_by_client, decided_at, comment, created_at, expires_at"
)


def to_dict(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row._mapping.items():
        if isinstance(value, UUID):
            value = str(value)
        elif hasattr(value, "isoformat"):
            value = value.isoformat()
        out[key] = value
    # The full args can be a whole note body; the preview already shows what matters.
    out.pop("args", None)
    return out


async def create(
    conn: AsyncConnection,
    proposal: Proposal,
    *,
    run_id: UUID | None,
    session_id: UUID,
    client_id: UUID | None,
    ttl: timedelta,
) -> dict[str, Any]:
    row = (
        await conn.execute(
            text(
                f"""
                INSERT INTO approvals (id, run_id, session_id, tool, args, args_hash, preview,
                                       requested_by_client, expires_at)
                VALUES (:id, :rid, :sid, :tool, CAST(:args AS jsonb), :ah,
                        CAST(:preview AS jsonb), :cid, now() + :ttl)
                RETURNING {COLUMNS}
                """
            ),
            {
                "id": uuid7(),
                "rid": run_id,
                "sid": session_id,
                "tool": proposal.tool,
                "args": json.dumps(proposal.args, ensure_ascii=False),
                "ah": proposal.args_hash,
                "preview": json.dumps(proposal.preview, ensure_ascii=False),
                "cid": client_id,
                "ttl": ttl,
            },
        )
    ).one()
    approval = to_dict(row)
    await store.append_event(conn, session_id, "approval.requested", {"approval": approval})
    return approval


async def get(conn: AsyncConnection, approval_id: UUID, *, lock: bool = False) -> Any:
    return (
        await conn.execute(
            text(f"SELECT {COLUMNS} FROM approvals WHERE id = :id{' FOR UPDATE' if lock else ''}"),
            {"id": approval_id},
        )
    ).first()


async def list_(
    conn: AsyncConnection,
    *,
    status: str | None = None,
    session_id: UUID | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses, params = ["true"], {"limit": limit}
    if status:
        clauses.append("status = :status")
        params["status"] = status
    if session_id:
        clauses.append("session_id = :sid")
        params["sid"] = session_id
    rows = await conn.execute(
        text(
            f"SELECT {COLUMNS} FROM approvals WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT :limit"
        ),
        params,
    )
    return [to_dict(r) for r in rows]


async def _resolved(conn: AsyncConnection, row: Any, action: str, actor: UUID | None) -> None:
    approval = to_dict(row)
    await conn.execute(
        text(
            """
            INSERT INTO audit_log (actor_client_id, session_id, run_id, action, target_path,
                                   args_hash, approval_id, approved_by_client_id, outcome)
            VALUES (:actor, :sid, :rid, :action, :target, :ah, :aid, :approver, :outcome)
            """
        ),
        {
            "actor": actor,
            "sid": row.session_id,
            "rid": row.run_id,
            "action": action,
            "target": (row.preview or {}).get("path"),
            "ah": row.args_hash,
            "aid": row.id,
            "approver": row.decided_by_client,
            "outcome": row.status,
        },
    )
    await store.append_event(conn, row.session_id, "approval.resolved", {"approval": approval})


async def decide(
    conn: AsyncConnection,
    approval_id: UUID,
    decision: str,
    client: Client,
    comment: str | None = None,
) -> dict[str, Any]:
    """Approve or reject a pending approval. The caller kicks the session to resume the run."""
    client.require("approve")
    if decision not in ("approve", "reject"):
        raise NotesAIError(ErrorCode.INVALID_ARGS, "decision must be approve or reject")
    row = await get(conn, approval_id, lock=True)
    if row is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "approval not found")
    if row.status != "pending":
        raise NotesAIError(ErrorCode.CONFLICT, f"approval is already {row.status}")
    status = "approved" if decision == "approve" else "rejected"
    row = (
        await conn.execute(
            text(
                f"""
                UPDATE approvals SET
                    status = CASE WHEN expires_at <= now() THEN 'expired' ELSE :status END,
                    decided_by_client = CASE WHEN expires_at <= now() THEN NULL ELSE :cid END,
                    decided_at = now(), comment = :comment
                WHERE id = :id
                RETURNING {COLUMNS}
                """
            ),
            {"id": approval_id, "status": status, "cid": client.id, "comment": comment},
        )
    ).one()
    # An overdue approval can't be approved any more: it is recorded (and returned) as expired.
    await _resolved(conn, row, "approval.decide", client.id)
    return to_dict(row)


async def close_pending(
    conn: AsyncConnection, *, status: str, run_id: UUID | None = None, comment: str | None = None
) -> list[Any]:
    """Expire overdue approvals (sweep), or close a run's pending ones (`run_id`: cancel or a
    failed run). Returns the closed rows."""
    where = "run_id = :rid" if run_id else "expires_at <= now()"
    rows = (
        await conn.execute(
            text(
                f"""
                UPDATE approvals SET status = :status, decided_at = now(),
                                     comment = coalesce(:comment, comment)
                WHERE status = 'pending' AND {where}
                RETURNING {COLUMNS}
                """
            ),
            {"status": status, "rid": run_id, "comment": comment},
        )
    ).all()
    for row in rows:
        await _resolved(conn, row, f"approval.{status}", None)
    return rows
