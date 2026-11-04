"""Approvals (§2.12): list them, approve or reject. Deciding resumes the parked run."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from notes_ai.api.auth import Owner
from notes_ai.api.sessions import orchestrator
from notes_ai.core.db import get_engine
from notes_ai.tools import approvals

router = APIRouter(tags=["approvals"])


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str | None = Field(default=None, max_length=2000)


@router.get("/approvals")
async def list_approvals(
    principal: Owner,
    status: Literal["pending", "approved", "rejected", "expired", "stale"] | None = None,
    session_id: UUID | None = None,
    limit: int = 100,
):
    principal.client.require("sessions")
    async with get_engine().connect() as conn:
        rows = await approvals.list_(
            conn, status=status, session_id=session_id, limit=max(1, min(limit, 500))
        )
    return {"approvals": rows}


@router.post("/approvals/{approval_id}")
async def decide(approval_id: UUID, body: Decision, principal: Owner, request: Request):
    approval = await orchestrator(request).decide(
        approval_id, body.decision, principal.client, body.comment
    )
    return {"approval": approval}
