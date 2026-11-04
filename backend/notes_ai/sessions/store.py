"""Sessions, messages and the session event log (§2.9).

Every observable change is a `session_events` row plus `NOTIFY session_events '<sid>:<eid>'`, in
the transaction that made the change, so subscribers never see an event for uncommitted state.
"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.core.ids import uuid7

CHANNEL = "session_events"
TITLE_CHARS = 60

_SESSION_COLS = "id, title, origin_client_id, kind, status, created_at, updated_at"
# Session events carry the origin's kind too, so a feed subscriber can badge an MCP session.
_SESSION_RETURNING = (
    f"{_SESSION_COLS}, (SELECT kind FROM clients c WHERE c.id = origin_client_id) AS origin_kind"
)
_MESSAGE_COLS = "id, session_id, role, content, citations, meta, status, run_id, created_at"


def _jsonable(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row._mapping.items():
        if isinstance(value, UUID):
            value = str(value)
        elif hasattr(value, "isoformat"):
            value = value.isoformat()
        out[key] = value
    return out


async def append_event(
    conn: AsyncConnection, session_id: UUID, type_: str, payload: dict[str, Any]
) -> int:
    row = (
        await conn.execute(
            text(
                """
                WITH e AS (
                    INSERT INTO session_events (session_id, type, payload)
                    VALUES (:sid, :type, CAST(:payload AS jsonb))
                    RETURNING id
                )
                SELECT id, pg_notify(:channel, CAST(:sid AS text) || ':' || id) FROM e
                """
            ),
            {
                "sid": session_id,
                "type": type_,
                "payload": json.dumps(payload, default=str),
                "channel": CHANNEL,
            },
        )
    ).one()
    return row.id


async def events_after(
    conn: AsyncConnection, session_id: UUID, after_id: int, limit: int = 1000
) -> list[dict[str, Any]]:
    rows = await conn.execute(
        text(
            "SELECT id, session_id, type, payload, created_at FROM session_events "
            "WHERE session_id = :sid AND id > :after ORDER BY id LIMIT :limit"
        ),
        {"sid": session_id, "after": after_id, "limit": limit},
    )
    return [_jsonable(r) for r in rows]


async def event_by_id(conn: AsyncConnection, event_id: int) -> dict[str, Any] | None:
    row = (
        await conn.execute(
            text(
                "SELECT id, session_id, type, payload, created_at FROM session_events "
                "WHERE id = :id"
            ),
            {"id": event_id},
        )
    ).first()
    return _jsonable(row) if row else None


async def create_session(
    conn: AsyncConnection, client_id: UUID | None, title: str | None = None, kind: str = "chat"
) -> dict[str, Any]:
    row = (
        await conn.execute(
            text(
                "INSERT INTO sessions (id, title, origin_client_id, kind) "
                f"VALUES (:id, :title, :cid, :kind) RETURNING {_SESSION_RETURNING}"
            ),
            {"id": uuid7(), "title": title, "cid": client_id, "kind": kind},
        )
    ).one()
    session = _jsonable(row)
    await append_event(conn, row.id, "session.created", {"session": session})
    return session


async def tools_session(conn: AsyncConnection, client_id: UUID, name: str) -> UUID:
    """The MCP client's `tools` session: it holds the approvals (and events) of gated writes the
    client calls directly, so the web UI shows them like any other session."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"tools:{client_id}"}
    )
    row = (
        await conn.execute(
            text(
                "SELECT id, status FROM sessions WHERE origin_client_id = :cid AND kind = 'tools'"
            ),
            {"cid": client_id},
        )
    ).first()
    if row is None:
        session = await create_session(conn, client_id, f"{name} · MCP tools", kind="tools")
        return UUID(session["id"])
    if row.status == "archived":  # a new approval brings it back to the list
        await update_session(conn, row.id, title=None, status="active")
    return row.id


async def get_session(conn: AsyncConnection, session_id: UUID) -> dict[str, Any] | None:
    row = (
        await conn.execute(
            text(
                f"""
                SELECT {_SESSION_COLS},
                       (SELECT kind FROM clients c WHERE c.id = s.origin_client_id) AS origin_kind,
                       (SELECT id FROM runs r WHERE r.session_id = s.id
                          AND r.status IN ('running', 'waiting_approval')
                        ORDER BY r.started_at DESC LIMIT 1) AS active_run_id,
                       (SELECT coalesce(max(id), 0) FROM session_events e
                        WHERE e.session_id = s.id) AS last_event_id
                FROM sessions s WHERE id = :id
                """
            ),
            {"id": session_id},
        )
    ).first()
    return _jsonable(row) if row else None


async def list_sessions(
    conn: AsyncConnection, *, status: str = "active", limit: int = 100
) -> list[dict[str, Any]]:
    rows = await conn.execute(
        text(
            f"""
            SELECT {_SESSION_COLS},
                   (SELECT kind FROM clients c WHERE c.id = s.origin_client_id) AS origin_kind
            FROM sessions s WHERE status = :status ORDER BY updated_at DESC LIMIT :limit
            """
        ),
        {"status": status, "limit": limit},
    )
    return [_jsonable(r) for r in rows]


async def update_session(
    conn: AsyncConnection, session_id: UUID, *, title: str | None, status: str | None
) -> dict[str, Any] | None:
    row = (
        await conn.execute(
            text(
                f"""
                UPDATE sessions SET title = coalesce(:title, title),
                                    status = coalesce(:status, status),
                                    updated_at = now()
                WHERE id = :id RETURNING {_SESSION_RETURNING}
                """
            ),
            {"id": session_id, "title": title, "status": status},
        )
    ).first()
    if row is None:
        return None
    session = _jsonable(row)
    await append_event(conn, session_id, "session.updated", {"session": session})
    return session


async def delete_session(conn: AsyncConnection, session_id: UUID, client_id: UUID | None) -> bool:
    """Delete a session and, by cascade, its messages, events, runs, steps and approvals.

    `audit_log` has no foreign keys and keeps its rows; the deletion itself is audited.
    """
    row = (
        await conn.execute(
            text("DELETE FROM sessions WHERE id = :id RETURNING id"), {"id": session_id}
        )
    ).first()
    if row is None:
        return False
    await conn.execute(
        text(
            "INSERT INTO audit_log (actor_client_id, session_id, action, outcome) "
            "VALUES (:cid, :sid, 'session.delete', 'applied')"
        ),
        {"cid": client_id, "sid": session_id},
    )
    return True


async def add_message(
    conn: AsyncConnection,
    session_id: UUID,
    role: str,
    content: str,
    *,
    message_id: UUID | None = None,
    status: str = "done",
    client_id: UUID | None = None,
    run_id: UUID | None = None,
    citations: list[dict[str, Any]] | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row = (
        await conn.execute(
            text(
                f"""
                INSERT INTO messages (id, session_id, role, content, citations, meta, status,
                                      client_id, run_id)
                VALUES (:id, :sid, :role, :content, CAST(:citations AS jsonb),
                        CAST(:meta AS jsonb), :status, :cid, :run_id)
                RETURNING {_MESSAGE_COLS}
                """
            ),
            {
                "id": message_id or uuid7(),
                "sid": session_id,
                "role": role,
                "content": content,
                "citations": json.dumps(citations) if citations is not None else None,
                "meta": json.dumps(meta or {}),
                "status": status,
                "cid": client_id,
                "run_id": run_id,
            },
        )
    ).one()
    # The first user message names an untitled session.
    await conn.execute(
        text(
            """
            UPDATE sessions SET updated_at = now(),
                title = CASE WHEN title IS NULL AND :role = 'user' THEN :title ELSE title END
            WHERE id = :sid
            """
        ),
        {"sid": session_id, "role": role, "title": _title(content)},
    )
    message = _jsonable(row)
    event = "message.created" if role == "user" else "message.completed"
    await append_event(conn, session_id, event, {"message": message})
    return message


async def list_messages(
    conn: AsyncConnection, session_id: UUID, limit: int = 500
) -> list[dict[str, Any]]:
    rows = await conn.execute(
        text(
            f"""
            SELECT * FROM (
                SELECT {_MESSAGE_COLS},
                       (SELECT f.rating FROM feedback f WHERE f.message_id = messages.id)
                           AS feedback
                FROM messages WHERE session_id = :sid
                ORDER BY created_at DESC, id DESC LIMIT :limit
            ) m ORDER BY created_at, id
            """
        ),
        {"sid": session_id, "limit": limit},
    )
    return [_jsonable(r) for r in rows]


def _title(content: str) -> str:
    line = " ".join(content.split())
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…"
