"""Sessions, messages and runs (§2.12)."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from notes_ai.api.auth import Owner
from notes_ai.core.db import get_engine
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.orchestrator.runs import Orchestrator
from notes_ai.sessions import store

router = APIRouter(tags=["sessions"])

MAX_MESSAGE_CHARS = 20_000


class SessionCreate(BaseModel):
    title: str | None = Field(default=None, max_length=200)


class SessionPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    status: Literal["active", "archived"] | None = None


class MessageCreate(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


def orchestrator(request: Request) -> Orchestrator:
    return request.app.state.runtime.orchestrator


@router.get("/sessions")
async def list_sessions(principal: Owner, status: Literal["active", "archived"] = "active"):
    principal.client.require("sessions")
    async with get_engine().connect() as conn:
        return {"sessions": await store.list_sessions(conn, status=status)}


@router.post("/sessions", status_code=201)
async def create_session(body: SessionCreate, principal: Owner):
    principal.client.require("sessions")
    async with get_engine().begin() as conn:
        return await store.create_session(conn, principal.client.id, body.title)


@router.get("/sessions/{session_id}")
async def get_session(session_id: UUID, principal: Owner):
    principal.client.require("sessions")
    async with get_engine().connect() as conn:
        session = await store.get_session(conn, session_id)
    if session is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")
    return session


@router.patch("/sessions/{session_id}")
async def patch_session(session_id: UUID, body: SessionPatch, principal: Owner):
    principal.client.require("sessions")
    async with get_engine().begin() as conn:
        session = await store.update_session(conn, session_id, title=body.title, status=body.status)
    if session is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")
    return session


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, principal: Owner, request: Request) -> None:
    if not await orchestrator(request).delete_session(session_id, principal.client):
        raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")


@router.get("/sessions/{session_id}/messages")
async def list_messages(session_id: UUID, principal: Owner):
    principal.client.require("sessions")
    async with get_engine().connect() as conn:
        if await store.get_session(conn, session_id) is None:
            raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")
        return {"messages": await store.list_messages(conn, session_id)}


@router.post("/sessions/{session_id}/messages", status_code=202)
async def post_message(session_id: UUID, body: MessageCreate, principal: Owner, request: Request):
    submitted = await orchestrator(request).submit(session_id, principal.client, body.text)
    return {"message": submitted.message}


@router.post("/runs/{run_id}/cancel", status_code=202)
async def cancel_run(run_id: UUID, principal: Owner, request: Request):
    principal.client.require("sessions")
    if not await orchestrator(request).cancel(run_id):
        raise NotesAIError(ErrorCode.NOT_FOUND, "no active run with this id")
    return {"run_id": str(run_id), "status": "cancelling"}
