"""Feedback (§2.12, §3.2): 👍/👎 per assistant message, with an optional comment.

One rating per message (a later one replaces it). A 👎 within 24 h of the run marks the run as not
`resolved`. A `message.feedback` event lets other open tabs update.
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import text

from notes_ai.api.auth import Owner
from notes_ai.core.db import get_engine
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.sessions import store

router = APIRouter(tags=["feedback"])


class FeedbackIn(BaseModel):
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=2000)


@router.post("/messages/{message_id}/feedback")
async def give_feedback(message_id: UUID, body: FeedbackIn, principal: Owner):
    principal.client.require("sessions")
    comment = (body.comment or "").strip() or None
    async with get_engine().begin() as conn:
        msg = (
            await conn.execute(
                text("SELECT id, session_id, role, run_id FROM messages WHERE id = :id"),
                {"id": message_id},
            )
        ).one_or_none()
        if msg is None:
            raise NotesAIError(ErrorCode.NOT_FOUND, "message not found")
        if msg.role != "assistant":
            raise NotesAIError(ErrorCode.INVALID_ARGS, "only assistant messages take feedback")
        row = (
            await conn.execute(
                text(
                    """
                    INSERT INTO feedback (id, message_id, run_id, rating, comment)
                    VALUES (:id, :mid, :rid, :rating, :comment)
                    ON CONFLICT (message_id) DO UPDATE
                        SET rating = EXCLUDED.rating, comment = EXCLUDED.comment,
                            created_at = now()
                    RETURNING id, rating, comment, created_at
                    """
                ),
                {
                    "id": uuid7(),
                    "mid": message_id,
                    "rid": msg.run_id,
                    "rating": body.rating,
                    "comment": comment,
                },
            )
        ).one()
        if msg.run_id is not None:
            # 👎 within 24 h: not resolved. 👍 restores what the run itself earned.
            await conn.execute(
                text(
                    """
                    UPDATE runs r SET resolved = CASE
                        WHEN :rating = 'down' THEN false
                        ELSE (r.status = 'completed'
                              AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.run_id = r.id
                                  AND a.status IN ('rejected', 'expired', 'stale'))
                              AND NOT EXISTS (SELECT 1 FROM note_versions v WHERE v.run_id = r.id
                                  AND v.undone_by IS NOT NULL))
                    END
                    WHERE r.id = :rid AND r.started_at > now() - interval '24 hours'
                    """
                ),
                {"rating": body.rating, "rid": msg.run_id},
            )
        await store.append_event(
            conn,
            msg.session_id,
            "message.feedback",
            {"message_id": str(message_id), "rating": body.rating},
        )
    return {
        "message_id": str(message_id),
        "rating": row.rating,
        "comment": row.comment,
        "created_at": row.created_at.isoformat(),
    }
