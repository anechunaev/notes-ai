"""In-process fan-out of session events (§2.9).

One `LISTEN session_events` connection per process. A NOTIFY carries only `<session_id>:<event_id>`;
the row is loaded from `session_events` and handed to every local subscriber of that session.
Token deltas are never persisted: `publish_transient` delivers them locally, and the partial
text of each active run is buffered so a late subscriber can catch up. They also reach the other
processes (a run in `mcp` streams into a browser connected to `api`): every ~100 ms the pending
transients of each session are coalesced into one `NOTIFY session_transient '<json>'`, tagged with
this process's id so its own echo is dropped.

The feed (`subscribe_all`) gets the session-list events of every session (`FEED_TYPES`), so a new
MCP session or approval shows up in an open browser tab without subscribing to it first.

System events (`subscribe_system`): `NOTIFY system_events` from any process (obs/degraded.py)
becomes a transient `system.degraded {deps}` for every connected socket.

If the LISTEN connection drops, subscribers get a `bus.resync` event once it is back and replay
from their last event id.
"""

import asyncio
import contextlib
import json
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import psycopg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.obs import degraded
from notes_ai.obs.logging import get_logger
from notes_ai.sessions import store

log = get_logger(__name__)

QUEUE_SIZE = 2000
RECONNECT_MAX_S = 10.0
TRANSIENT_CHANNEL = "session_transient"
ENDED_RUNS_KEPT = 256
RUN_ENDS = frozenset(
    {"run.waiting", "run.interrupted", "run.completed", "run.failed", "run.cancelled"}
)
TRANSIENT_FLUSH_S = 0.1
TRANSIENT_MAX_CHARS = 3000  # delta text per NOTIFY; the payload limit is 8000 bytes
FEED_TYPES = frozenset(
    {
        "session.created",
        "session.updated",
        "approval.requested",
        "approval.resolved",
        "run.started",
        "run.waiting",
        "run.interrupted",
        "run.completed",
        "run.failed",
        "run.cancelled",
    }
)


@dataclass
class Partial:
    run_id: str
    message_id: str
    text: str = ""


@dataclass(eq=False)
class Subscription:
    session_id: UUID | None  # None: the feed of every session
    queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=QUEUE_SIZE)
    )

    def put(self, event: dict[str, Any]) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # A stalled consumer: drop the backlog and make it replay from the table.
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(
                {
                    "id": None,
                    "type": "bus.resync",
                    "payload": {},
                    "session_id": str(self.session_id) if self.session_id else None,
                }
            )


class EventBus:
    def __init__(
        self,
        engine: AsyncEngine,
        dsn: str | None,
        tracker: degraded.DegradedTracker | None = None,
    ):
        self.engine = engine
        self.dsn = dsn
        self.tracker = tracker
        self._system: set[Subscription] = set()
        self._subs: dict[UUID, set[Subscription]] = defaultdict(set)
        self._feed: set[Subscription] = set()
        self._partials: dict[UUID, Partial] = {}
        self._task: asyncio.Task[None] | None = None
        self._flusher: asyncio.Task[None] | None = None
        self._outbox: dict[UUID, list[dict[str, Any]]] = {}
        self._wake = asyncio.Event()
        self._ready = asyncio.Event()
        self.origin = uuid.uuid4().hex[:12]
        # Runs that ended: a coalesced delta from another process can arrive after the end event.
        self._ended: deque[str] = deque(maxlen=ENDED_RUNS_KEPT)

    async def start(self) -> None:
        if self.dsn is not None and self._task is None:
            self._task = asyncio.create_task(self._listen(), name="event-bus")
            self._flusher = asyncio.create_task(self._flush_loop(), name="event-bus-flush")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._ready.wait(), timeout=5)

    async def stop(self) -> None:
        for task in (self._task, self._flusher):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._task = self._flusher = None

    def subscribe(self, session_id: UUID) -> Subscription:
        sub = Subscription(session_id)
        self._subs[session_id].add(sub)
        return sub

    def subscribe_all(self) -> Subscription:
        """The feed: session-list events (`FEED_TYPES`) of every session, live only (no replay)."""
        sub = Subscription(None)
        self._feed.add(sub)
        return sub

    def subscribe_system(self) -> Subscription:
        """System events (`system.degraded`), live only."""
        sub = Subscription(None)
        self._system.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        if sub.session_id is None:
            self._feed.discard(sub)
            self._system.discard(sub)
            return
        subs = self._subs.get(sub.session_id)
        if subs is not None:
            subs.discard(sub)
            if not subs:
                del self._subs[sub.session_id]

    async def replay(self, session_id: UUID, after_id: int) -> list[dict[str, Any]]:
        async with self.engine.connect() as conn:
            return await store.events_after(conn, session_id, after_id)

    def partial(self, session_id: UUID) -> Partial | None:
        return self._partials.get(session_id)

    def publish_transient(self, session_id: UUID, type_: str, payload: dict[str, Any]) -> None:
        """Not persisted: token deltas (and resets of a regenerated answer)."""
        if self._flusher is not None:
            self._outbox.setdefault(session_id, []).append({"type": type_, "payload": payload})
            self._wake.set()
        self._apply_transient(session_id, type_, payload)

    def _apply_transient(self, session_id: UUID, type_: str, payload: dict[str, Any]) -> None:
        if type_ == "message.delta":
            p = self._partials.get(session_id)
            if p is None or p.message_id != payload["message_id"]:
                p = self._partials[session_id] = Partial(payload["run_id"], payload["message_id"])
            p.text += payload["delta"]
        elif type_ == "message.reset":
            self._partials.pop(session_id, None)
        self._deliver(session_id, {"id": None, "type": type_, "payload": payload})

    def end_partial(self, session_id: UUID) -> None:
        self._partials.pop(session_id, None)

    async def dispatch(self, session_id: UUID, event_id: int) -> None:
        """Deliver a persisted event. Called for every NOTIFY (and directly by tests)."""
        if not self._subs.get(session_id) and not self._feed:
            return
        async with self.engine.connect() as conn:
            event = await store.event_by_id(conn, event_id)
        if event is not None:
            self._deliver(session_id, event)

    def _deliver(self, session_id: UUID, event: dict[str, Any]) -> None:
        event.setdefault("session_id", str(session_id))
        if event["type"] in RUN_ENDS:  # also ends partials streamed from another process
            self._partials.pop(session_id, None)
            self._ended.append((event.get("payload") or {}).get("run_id"))
        elif event["type"] == "run.started":  # a parked run resumes under the same id
            with contextlib.suppress(ValueError):
                self._ended.remove((event.get("payload") or {}).get("run_id"))
        for sub in list(self._subs.get(session_id, ())):
            sub.put(event)
        if event["id"] is not None and event["type"] in FEED_TYPES:
            for sub in list(self._feed):
                sub.put(event)

    # -- transients across processes ----------------------------------------------------------

    async def _flush_loop(self) -> None:
        while True:
            await self._wake.wait()
            await asyncio.sleep(TRANSIENT_FLUSH_S)
            self._wake.clear()
            outbox, self._outbox = self._outbox, {}
            try:
                async with self.engine.begin() as conn:
                    for session_id, events in outbox.items():
                        for event in _coalesce(events):
                            body = {"o": self.origin, "s": str(session_id), **event}
                            await conn.execute(
                                text("SELECT pg_notify(:ch, :body)"),
                                {"ch": TRANSIENT_CHANNEL, "body": json.dumps(body)},
                            )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # deltas are best effort; the final message is persisted
                log.warning("bus.transient_flush_failed", error=str(exc)[:200])

    def _system_event(self, raw: str) -> None:
        deps = json.loads(raw).get("deps") or {}
        if self.tracker is not None:
            self.tracker.observe(deps)
        for sub in list(self._system):
            sub.put(degraded.event(deps))

    def _remote_transient(self, raw: str) -> None:
        body = json.loads(raw)
        if body.get("o") == self.origin or body["payload"].get("run_id") in self._ended:
            return
        self._apply_transient(UUID(body["s"]), body["type"], body["payload"])

    async def _listen(self) -> None:
        delay = 0.5
        first = True
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(self.dsn, autocommit=True) as conn:
                    await conn.execute(f"LISTEN {store.CHANNEL}")
                    await conn.execute(f"LISTEN {TRANSIENT_CHANNEL}")
                    await conn.execute(f"LISTEN {degraded.CHANNEL}")
                    self._ready.set()
                    if not first:
                        for sid in list(self._subs):
                            self._deliver(sid, {"id": None, "type": "bus.resync", "payload": {}})
                        for sub in list(self._feed):
                            sub.put({"id": None, "type": "bus.resync", "payload": {}})
                    first, delay = False, 0.5
                    async for note in conn.notifies():
                        try:
                            if note.channel == TRANSIENT_CHANNEL:
                                self._remote_transient(note.payload)
                                continue
                            if note.channel == degraded.CHANNEL:
                                self._system_event(note.payload)
                                continue
                            sid, _, eid = note.payload.partition(":")
                            await self.dispatch(UUID(sid), int(eid))
                        except Exception:
                            log.exception("bus.dispatch_failed", payload=note.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("bus.listen_lost", error=str(exc)[:200], retry_in=delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_S)


def _coalesce(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive deltas of one message into NOTIFY-sized pieces."""
    out: list[dict[str, Any]] = []
    for event in events:
        last = out[-1] if out else None
        p = event["payload"]
        if (
            event["type"] == "message.delta"
            and last is not None
            and last["type"] == "message.delta"
            and last["payload"]["message_id"] == p["message_id"]
            and len(last["payload"]["delta"]) + len(p["delta"]) <= TRANSIENT_MAX_CHARS
        ):
            last["payload"] = {**last["payload"], "delta": last["payload"]["delta"] + p["delta"]}
        elif event["type"] == "message.delta" and len(p["delta"]) > TRANSIENT_MAX_CHARS:
            d = p["delta"]
            for i in range(0, len(d), TRANSIENT_MAX_CHARS):
                out.append(
                    {
                        "type": event["type"],
                        "payload": {**p, "delta": d[i : i + TRANSIENT_MAX_CHARS]},
                    }
                )
        else:
            out.append({"type": event["type"], "payload": dict(p)})
    return out
