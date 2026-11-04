"""WebSocket hub (§2.9, §2.12).

Client → server:
  {"type": "subscribe", "session_id", "last_event_id"}   replay missed events, then live ones
  {"type": "unsubscribe", "session_id"}
  {"type": "watch"} / {"type": "unwatch"}                the feed: session-list events of every
                                                         session (new sessions, approvals, run
                                                         status), live only; reload lists first
  {"type": "user.message", "session_id", "text", "csrf"}
  {"type": "run.cancel", "run_id", "csrf"}
  {"type": "approval.decide", "approval_id", "decision": "approve"|"reject", "comment", "csrf"}
  {"type": "ping"}
Server → client: session events `{id, session_id, type, payload, created_at}` (transient ones
have `id: null`), `subscribed` (with the partial answer of an active run), `error`, `pong`, and
`system.degraded {deps}` (on connect while degraded, and whenever a dependency goes down or
recovers).

The cookie authenticates the socket; the Host/Origin guard has already vetted the upgrade.
Mutating messages carry the CSRF token like REST requests do.
"""

import asyncio
import contextlib
import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from notes_ai.api.auth import COOKIE, Principal, csrf_ok, principal_from_token
from notes_ai.core.db import get_engine
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.obs import degraded
from notes_ai.obs.logging import get_logger
from notes_ai.sessions import store
from notes_ai.sessions.bus import EventBus

log = get_logger(__name__)

router = APIRouter()

REPLAY_PAGE = 1000
MAX_SUBSCRIPTIONS = 20


class Hub:
    """One connected socket and its session subscriptions."""

    def __init__(self, websocket: WebSocket, principal: Principal):
        self.ws = websocket
        self.principal = principal
        self.runtime = websocket.app.state.runtime
        self.bus: EventBus = self.runtime.bus
        self.forwarders: dict[UUID, asyncio.Task[None]] = {}
        self.feed: asyncio.Task[None] | None = None
        self.system: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()

    async def send(self, message: dict[str, Any]) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(message, default=str, ensure_ascii=False))

    async def error(self, code: str, message: str, ref: Any = None) -> None:
        await self.send(
            {"type": "error", "payload": {"code": code, "message": message, "ref": ref}}
        )

    async def handle(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "ping":
            await self.send({"type": "pong"})
        elif kind == "subscribe":
            await self.subscribe(UUID(str(msg["session_id"])), int(msg.get("last_event_id") or 0))
        elif kind == "watch":
            self.principal.client.require("sessions")
            if self.feed is None or self.feed.done():
                self.feed = asyncio.create_task(self._forward_feed())
        elif kind == "unwatch":
            if self.feed is not None:
                self.feed.cancel()
                self.feed = None
        elif kind == "unsubscribe":
            task = self.forwarders.pop(UUID(str(msg["session_id"])), None)
            if task is not None:
                task.cancel()
        elif kind in ("user.message", "run.cancel", "approval.decide"):
            if not csrf_ok(self.principal.csrf_token, msg.get("csrf")):
                await self.error("csrf", "missing or invalid CSRF token", kind)
                return
            orchestrator = self.runtime.orchestrator
            if kind == "user.message":
                await orchestrator.submit(
                    UUID(str(msg["session_id"])), self.principal.client, str(msg.get("text", ""))
                )
            elif kind == "approval.decide":
                comment = msg.get("comment")
                await orchestrator.decide(
                    UUID(str(msg["approval_id"])),
                    str(msg.get("decision")),
                    self.principal.client,
                    str(comment)[:2000] if comment else None,
                )
            elif not await orchestrator.cancel(UUID(str(msg["run_id"]))):
                await self.error("not_found", "no active run with this id", kind)
        else:
            await self.error("invalid_args", f"unknown message type {kind!r}")

    async def subscribe(self, session_id: UUID, last_event_id: int) -> None:
        self.principal.client.require("sessions")
        async with get_engine().connect() as conn:
            if await store.get_session(conn, session_id) is None:
                raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")
        if session_id in self.forwarders:
            self.forwarders.pop(session_id).cancel()
        if len(self.forwarders) >= MAX_SUBSCRIPTIONS:
            raise NotesAIError(ErrorCode.INVALID_ARGS, "too many subscriptions on one socket")
        self.forwarders[session_id] = asyncio.create_task(self._forward(session_id, last_event_id))

    async def _forward(self, session_id: UUID, last_id: int) -> None:
        sub = self.bus.subscribe(session_id)
        # Snapshot synchronously right after subscribing: later deltas are in the queue, earlier
        # ones are in the snapshot, so the client sees each delta exactly once.
        partial = self.bus.partial(session_id)
        snapshot = (
            {"run_id": partial.run_id, "message_id": partial.message_id, "text": partial.text}
            if partial
            else None
        )
        try:
            last_id = await self._replay(session_id, last_id)
            await self.send(
                {
                    "type": "subscribed",
                    "session_id": str(session_id),
                    "payload": {"last_event_id": last_id, "partial": snapshot},
                }
            )
            while True:
                event = await sub.queue.get()
                if event["type"] == "bus.resync":
                    last_id = await self._replay(session_id, last_id)
                elif event["id"] is None:
                    await self.send(event)
                elif event["id"] > last_id:
                    await self.send(event)
                    last_id = event["id"]
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self.bus.unsubscribe(sub)

    async def _forward_feed(self) -> None:
        sub = self.bus.subscribe_all()
        try:
            await self.send({"type": "watching", "session_id": None, "payload": {}})
            while True:
                await self.send(await sub.queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self.bus.unsubscribe(sub)

    async def forward_system(self) -> None:
        """The current degraded set (if any; the UI also reads /health), then every change."""
        sub = self.bus.subscribe_system()
        try:
            async with get_engine().connect() as conn:
                deps = await degraded.current(conn)
            if deps:
                await self.send(degraded.event(deps))
            while True:
                event = await sub.queue.get()
                if event["type"] == "system.degraded":
                    await self.send(event)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self.bus.unsubscribe(sub)

    async def _replay(self, session_id: UUID, last_id: int) -> int:
        while True:
            async with get_engine().connect() as conn:
                events = await store.events_after(conn, session_id, last_id, REPLAY_PAGE)
            for event in events:
                await self.send(event)
                last_id = event["id"]
            if len(events) < REPLAY_PAGE:
                return last_id

    async def close(self) -> None:
        tasks = [*self.forwarders.values(), *(t for t in (self.feed, self.system) if t)]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    async with get_engine().connect() as conn:
        principal = await principal_from_token(conn, websocket.cookies.get(COOKIE))
    if principal is None:
        await websocket.close(code=4401, reason="login required")
        return
    await websocket.accept()
    hub = Hub(websocket, principal)
    hub.system = asyncio.create_task(hub.forward_system())
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise ValueError("expected a JSON object")
                await hub.handle(msg)
            except NotesAIError as exc:
                await hub.error(exc.code.value, exc.message, msg.get("type"))
            except (ValueError, KeyError, TypeError) as exc:
                await hub.error("invalid_args", f"bad message: {exc}")
    except WebSocketDisconnect:
        pass
    finally:
        await hub.close()
