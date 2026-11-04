"""Run lifecycle (§2.3, §2.9).

A user message is stored as `queued` and the session's queue is drained in order by whichever
process holds the session's advisory lock, so only one run per session is active at a time.
Each run streams the graph: token deltas go out as transient `message.delta` events, node updates
as `run.step`, and the end of the run persists the assistant message (with citations), the
evidence and the run totals in one transaction. A failed or cancelled run still ends with an
assistant message that says what happened.

A run that hits an approval interrupt is parked as `waiting_approval` (no task, no lock held).
The session's queue is blocked behind it: new messages wait until the approval is decided or
expires, then the run resumes from its checkpoint (`Command(resume=...)`) under the same run id,
with a fresh `run_timeout` window (waiting time isn't counted).

A run-less approval (a gated write called directly over MCP) has nothing to resume: `decide`
applies it right away, as the client that requested it, with the approval as the grant.

Rate limits (§4.3): `submit` takes a `chat` token for the sender, and each run (or resume) waits
for a run slot: at most `max_runs_per_client` per client in this process and `max_runs_global`
across processes.

Shutdown and resume (§4.1): `close()` stops new runs and sets the drain flag, so a running graph
stops at its next node boundary (`RunDrained`) with a clean checkpoint; a run still busy after
`shutdown_grace` is cancelled. Either way it is parked as `interrupted`. A run whose process died
stays `running` with a stale heartbeat. The drain that next holds the session's lock resumes such
a run from its checkpoint (`astream(None)`) under the same run id, once: `resumes` counts it, and
a run interrupted again fails with `interrupted`. Writes it had applied before are not applied
twice (tools/write.py). New runs get a context plan first (orchestrator/context.py).
"""

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from langgraph.types import Command
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from notes_ai.agent.graph import RunDrained, run_input, summarize_state
from notes_ai.agent.prompts import prompt_version
from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.context import ContextPlan, Summarizer
from notes_ai.policy.clients import Client, load_client
from notes_ai.policy.ratelimit import Limits
from notes_ai.sessions import store
from notes_ai.sessions.bus import EventBus
from notes_ai.tools import approvals
from notes_ai.tools.runner import RunContext, ToolOutcome, ToolRunner

log = get_logger(__name__)

HEARTBEAT_S = 15
LOCK_RETRY_S = 1.0
LOCK_RETRIES = 30
SWEEP_S = 30

FAILED_TEXT = "Sorry, this answer failed ({reason}). Nothing in your notes was changed."
CANCELLED_TEXT = "Cancelled. Nothing in your notes was changed."
INTERRUPTED_TEXT = (
    "This answer was interrupted by a restart. Nothing in your notes was changed; please ask again."
)


@dataclass(frozen=True)
class Submitted:
    message: dict[str, Any]


@dataclass(frozen=True)
class Work:
    """The next thing a session's drain does: start a queued message, or resume a parked run."""

    kind: str  # "message" | "resume" (a decided approval) | "recover" (interrupted or orphaned)
    row: Any


class Orchestrator:
    def __init__(
        self,
        engine: AsyncEngine,
        graph: Any,
        bus: EventBus,
        settings: Settings,
        *,
        model_name: str,
        tools: ToolRunner | None = None,
        limits: Limits | None = None,
        summarizer: Summarizer | None = None,
        drain: asyncio.Event | None = None,
    ):
        self.engine = engine
        self.graph = graph
        self.bus = bus
        self.settings = settings
        self.model_name = model_name
        self.tools = tools
        self.limits = limits or Limits(settings)
        self._drains: dict[UUID, asyncio.Task[None]] = {}
        self._runs: dict[UUID, asyncio.Task[None]] = {}
        self._sweeper: asyncio.Task[None] | None = None
        self._closing = False
        self.summarizer = summarizer
        # Shared with the graph (AgentDeps.drain): set, the next node raises RunDrained.
        self.drain = drain or asyncio.Event()

    # -- public API -----------------------------------------------------------------------

    async def submit(self, session_id: UUID, client: Client, text_: str) -> Submitted:
        client.require("read", "sessions")
        text_ = text_.strip()
        if not text_:
            raise NotesAIError(ErrorCode.INVALID_ARGS, "empty message")
        if self._closing:
            raise NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, "shutting down; try again shortly")
        self.limits.check("chat", client.id)
        async with self.engine.begin() as conn:
            if await store.get_session(conn, session_id) is None:
                raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")
            message = await store.add_message(
                conn, session_id, "user", text_, status="queued", client_id=client.id
            )
        self.kick(session_id)
        return Submitted(message)

    async def cancel(self, run_id: UUID) -> bool:
        task = self._runs.get(run_id)
        if task is not None:
            task.cancel()
            return True
        # A run parked on an approval has no task: close it here (atomically vs. a resume).
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "UPDATE runs SET status = 'cancelled' "
                        "WHERE id = :id AND status = 'waiting_approval' RETURNING session_id"
                    ),
                    {"id": run_id},
                )
            ).first()
            if row is None:
                return False
            await approvals.close_pending(
                conn, status="rejected", run_id=run_id, comment="cancelled"
            )
        await self._finish_failed(row.session_id, run_id, "cancelled", None)
        self.kick(row.session_id)
        return True

    async def decide(
        self, approval_id: UUID, decision: str, client: Client, comment: str | None = None
    ) -> dict[str, Any]:
        """Approve or reject a pending approval (web UI, WS, MCP), then resume its run, or apply
        it right away if it has no run (a raw MCP call)."""
        async with self.engine.begin() as conn:
            approval = await approvals.decide(conn, approval_id, decision, client, comment)
        if approval["run_id"] is None:
            outcome = await self.apply_runless(approval)
            if outcome is not None:
                approval["result"] = outcome.result
            return approval
        self.kick(UUID(approval["session_id"]))
        return approval

    async def apply_runless(self, approval: dict[str, Any]) -> ToolOutcome | None:
        """Apply (or report) a decided run-less approval as the client that requested it. The
        runner re-validates args_hash and base_hash; a conflict marks the approval stale."""
        if self.tools is None or approval["status"] != "approved":
            return None
        requester = approval.get("requested_by_client")
        async with self.engine.connect() as conn:
            client = await load_client(conn, UUID(requester)) if requester else None
        if client is None:
            client = Client.local_owner() if requester is None else None
        if client is None:  # the requester was revoked meanwhile: nothing is applied
            return None
        rc = RunContext(client, UUID(approval["session_id"]), None, read_first=False)
        return await self.tools.resolve(rc, UUID(approval["id"]))

    async def delete_session(self, session_id: UUID, client: Client) -> bool:
        """Permanently delete a session and its checkpoint thread. Refused while it has an
        active, queued or approval-waiting run. Returns False if the session doesn't exist."""
        client.require("sessions")
        key = {"k": f"session:{session_id}"}
        async with self.engine.connect() as lock_conn:
            got = (
                await lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"), key
                )
            ).scalar_one()
            await lock_conn.commit()
            if not got:
                raise NotesAIError(ErrorCode.CONFLICT, "session has an active run")
            try:
                async with self.engine.begin() as conn:
                    busy = (
                        await conn.execute(
                            text(
                                """
                                SELECT EXISTS (SELECT 1 FROM runs WHERE session_id = :sid
                                                 AND status IN ('running', 'waiting_approval'))
                                    OR EXISTS (SELECT 1 FROM messages WHERE session_id = :sid
                                                 AND status = 'queued')
                                """
                            ),
                            {"sid": session_id},
                        )
                    ).scalar_one()
                    if busy:
                        raise NotesAIError(ErrorCode.CONFLICT, "session has an active run")
                    if not await store.delete_session(conn, session_id, client.id):
                        return False
                # Rows first: a failure here leaves only an orphaned checkpoint thread.
                saver = getattr(self.graph, "checkpointer", None)
                if saver is not None:
                    try:
                        await saver.adelete_thread(str(session_id))
                    except Exception:
                        log.exception(
                            "session.checkpoint_delete_failed", session_id=str(session_id)
                        )
                # Not persisted (its session_events row is gone): local subscribers only.
                self.bus.publish_transient(
                    session_id, "session.deleted", {"session_id": str(session_id)}
                )
                return True
            finally:
                await lock_conn.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), key
                )
                await lock_conn.commit()

    def kick(self, session_id: UUID) -> None:
        """Make sure this session's queue is being drained (by this process or another)."""
        if self._closing:
            return
        task = self._drains.get(session_id)
        if task is None or task.done():
            self._drains[session_id] = asyncio.create_task(
                self._drain(session_id), name=f"drain-{session_id}"
            )

    async def start(self) -> None:
        await self.sweep(startup=True)
        self._sweeper = asyncio.create_task(self._sweep_loop(), name="run-sweeper")

    async def close(self) -> None:
        """Graceful shutdown: no new runs; active runs stop at their next node boundary (or are
        cancelled after `shutdown_grace`) and are left `interrupted` for the next process."""
        self._closing = True
        self.drain.set()
        if self._sweeper is not None:
            self._sweeper.cancel()
        running = [t for t in self._runs.values() if not t.done()]
        if running:
            log.info("run.draining", runs=len(running))
            grace = self.settings.shutdown_grace.total_seconds()
            _, late = await asyncio.wait(running, timeout=grace)
            for task in late:
                task.cancel()
            if late:
                await asyncio.wait(late, timeout=5)
        if self.tools is not None:
            await self.tools.wait_writes()
        tasks = [t for t in (*self._drains.values(), self._sweeper) if t is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def wait_idle(self, session_id: UUID) -> None:
        """Tests and the CLI: wait until this process has drained the session."""
        while (task := self._drains.get(session_id)) is not None and not task.done():
            await asyncio.shield(task)

    # -- queue ----------------------------------------------------------------------------

    async def _drain(self, session_id: UUID) -> None:
        for _ in range(LOCK_RETRIES):
            async with self.engine.connect() as lock_conn:
                got = (
                    await lock_conn.execute(
                        text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"),
                        {"k": f"session:{session_id}"},
                    )
                ).scalar_one()
                await lock_conn.commit()
                if got:
                    try:
                        while (work := await self._next_work(session_id, locked=True)) is not None:
                            if self._closing:
                                return
                            async with self.limits.run_slot(work.row.client_id):
                                if work.kind == "resume":
                                    await self._resume(session_id, work.row)
                                elif work.kind == "recover":
                                    await self._recover(session_id, work.row)
                                else:
                                    await self._run(session_id, work.row)
                    finally:
                        await lock_conn.execute(
                            text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                            {"k": f"session:{session_id}"},
                        )
                        await lock_conn.commit()
            # Another process holds the lock: it drains our message too, unless it was just
            # finishing. Retry while something is still queued.
            if got or await self._next_work(session_id) is None:
                return
            await asyncio.sleep(LOCK_RETRY_S)

    async def _next_work(self, session_id: UUID, *, locked: bool = False) -> Work | None:
        """An interrupted run comes first, then a parked run: resume it once its approval is
        decided; while the approval is pending the session is blocked (queued messages wait
        behind it).

        Holding the session lock, any `running` run of the session is an orphan (its process
        died with the lock); without the lock only a stale heartbeat says so."""
        async with self.engine.connect() as conn:
            orphan = (
                await conn.execute(
                    text(
                        """
                        SELECT id, client_id, resumes, trigger_message_id FROM runs
                        WHERE session_id = :sid AND NOT (id = ANY(:mine))
                          AND (status = 'interrupted'
                               OR (status = 'running' AND (:locked OR coalesce(
                                       heartbeat_at, started_at)
                                   < now() - make_interval(secs => :stale))))
                        ORDER BY started_at LIMIT 1
                        """
                    ),
                    {
                        "sid": session_id,
                        "mine": list(self._runs),
                        "locked": locked,
                        "stale": self.settings.run_stale_after.total_seconds(),
                    },
                )
            ).first()
            if orphan is not None:
                return Work("recover", orphan)
            parked = (
                await conn.execute(
                    text(
                        """
                        SELECT r.id, r.client_id, a.id AS approval_id, a.status AS approval_status
                        FROM runs r
                        LEFT JOIN LATERAL (
                            SELECT id, status FROM approvals WHERE run_id = r.id
                            ORDER BY created_at DESC LIMIT 1
                        ) a ON true
                        WHERE r.session_id = :sid AND r.status = 'waiting_approval'
                        ORDER BY r.started_at LIMIT 1
                        """
                    ),
                    {"sid": session_id},
                )
            ).first()
            if parked is not None:
                return None if parked.approval_status == "pending" else Work("resume", parked)
            msg = (
                await conn.execute(
                    text(
                        "SELECT id, content, client_id FROM messages "
                        "WHERE session_id = :sid AND status = 'queued' "
                        "ORDER BY created_at, id LIMIT 1"
                    ),
                    {"sid": session_id},
                )
            ).first()
            return Work("message", msg) if msg is not None else None

    # -- one run --------------------------------------------------------------------------

    async def _run(self, session_id: UUID, msg: Any) -> None:
        run_id = uuid7()
        async with self.engine.begin() as conn:
            client = await load_client(conn, msg.client_id) if msg.client_id else None
            if client is None:
                client = Client.local_owner() if msg.client_id is None else None
            await conn.execute(
                text(
                    """
                    INSERT INTO runs (id, session_id, client_id, trigger_message_id, status,
                                      prompt_version, model, heartbeat_at)
                    VALUES (:id, :sid, :cid, :mid, 'running', :pv, :model, now())
                    """
                ),
                {
                    "id": run_id,
                    "sid": session_id,
                    "cid": client.id if client else None,
                    "mid": msg.id,
                    "pv": prompt_version(),
                    "model": self.model_name,
                },
            )
            await conn.execute(
                text("UPDATE messages SET status = 'done', run_id = :rid WHERE id = :mid"),
                {"rid": run_id, "mid": msg.id},
            )
            await store.append_event(
                conn,
                session_id,
                "run.started",
                {"run_id": str(run_id), "message_id": str(msg.id)},
            )
        if client is None:  # the sender's token was revoked while the message was queued
            await self._finish_failed(session_id, run_id, "forbidden", "client revoked")
            return
        inputs = await self._inputs(session_id, run_id, msg.id, msg.content, client)
        await self._supervise(session_id, run_id, inputs, resumed=False)

    async def _inputs(
        self, session_id: UUID, run_id: UUID, message_id: UUID, content: str, client: Client
    ) -> dict[str, Any]:
        plan = ContextPlan("", None)
        if self.summarizer is not None:
            try:
                plan = await self.summarizer.plan(session_id, run_id, message_id)
            except Exception:  # the summary is an optimization: run with the plain window
                log.exception("context.plan_failed", run_id=str(run_id))
        return run_input(
            content,
            message_id=str(message_id),
            run_id=str(run_id),
            scope=client.scope.with_excludes(self.settings.exclude_globs),
            client=client,
            session_id=str(session_id),
            session_summary=plan.summary,
            history_turns=plan.history_turns,
        )

    async def _recover(self, session_id: UUID, row: Any) -> None:
        """Resume an interrupted or orphaned run from its checkpoint, or fail it if it was
        already resumed once."""
        run_id = row.id
        async with self.engine.begin() as conn:
            claimed = (
                await conn.execute(
                    text(
                        "UPDATE runs SET status = 'running', heartbeat_at = now(), "
                        "resumes = resumes + 1 "
                        "WHERE id = :id AND status IN ('running', 'interrupted') AND resumes < 1 "
                        "RETURNING id"
                    ),
                    {"id": run_id},
                )
            ).first()
            client = None
            if claimed is not None:
                client = await load_client(conn, row.client_id) if row.client_id else None
                if client is None and row.client_id is None:
                    client = Client.local_owner()
                await store.append_event(
                    conn,
                    session_id,
                    "run.started",
                    {"run_id": str(run_id), "resumed": True, "recovered": True},
                )
        if claimed is None:
            await self._fail_interrupted(session_id, run_id)
            return
        if client is None:
            await self._finish_failed(session_id, run_id, "forbidden", "client revoked")
            return
        log.info("run.recovering", run_id=str(run_id))
        config = {"configurable": {"thread_id": str(session_id)}}
        snapshot = await self.graph.aget_state(config)
        inputs: Any = None  # continue from the checkpoint
        if (snapshot.values or {}).get("run_id") != str(run_id):
            # Interrupted before its first checkpoint: nothing ran, start it again.
            async with self.engine.connect() as conn:
                msg = (
                    await conn.execute(
                        text("SELECT id, content FROM messages WHERE id = :id"),
                        {"id": row.trigger_message_id},
                    )
                ).first()
            if msg is None:
                await self._fail_interrupted(session_id, run_id)
                return
            inputs = await self._inputs(session_id, run_id, msg.id, msg.content, client)
        await self._supervise(session_id, run_id, inputs, resumed=True)

    async def _interrupt(self, session_id: UUID, run_id: UUID) -> None:
        """Park a run stopped by shutdown; the next process resumes it."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET status = 'interrupted', heartbeat_at = NULL "
                    "WHERE id = :id AND status = 'running'"
                ),
                {"id": run_id},
            )
            await store.append_event(conn, session_id, "run.interrupted", {"run_id": str(run_id)})
        log.info("run.interrupted", run_id=str(run_id))

    async def _fail_interrupted(self, session_id: UUID, run_id: UUID) -> None:
        async with self.engine.begin() as conn:
            failed = (
                await conn.execute(
                    text(
                        "UPDATE runs SET status = 'failed', error_code = 'interrupted', "
                        "ended_at = now() WHERE id = :id AND status IN ('running', 'interrupted') "
                        "RETURNING id"
                    ),
                    {"id": run_id},
                )
            ).first()
            if failed is None:
                return
            await approvals.close_pending(
                conn, status="expired", run_id=run_id, comment="interrupted"
            )
            message = await store.add_message(
                conn,
                session_id,
                "assistant",
                INTERRUPTED_TEXT,
                run_id=run_id,
                status="failed",
                meta={"error_code": "interrupted"},
            )
            await store.append_event(
                conn,
                session_id,
                "run.failed",
                {
                    "run_id": str(run_id),
                    "message_id": message["id"],
                    "status": "failed",
                    "error_code": "interrupted",
                },
            )
        log.warning("run.interrupted_failed", run_id=str(run_id))

    async def _resume(self, session_id: UUID, parked: Any) -> None:
        """Continue a run parked on an approval that has now been decided (or expired)."""
        run_id = parked.id
        async with self.engine.begin() as conn:
            claimed = (
                await conn.execute(
                    text(
                        "UPDATE runs SET status = 'running', heartbeat_at = now() "
                        "WHERE id = :id AND status = 'waiting_approval' RETURNING id"
                    ),
                    {"id": run_id},
                )
            ).first()
            if claimed is None:  # cancelled meanwhile
                return
            client = await load_client(conn, parked.client_id) if parked.client_id else None
            if client is None and parked.client_id is None:
                client = Client.local_owner()
            await store.append_event(
                conn, session_id, "run.started", {"run_id": str(run_id), "resumed": True}
            )
        if client is None:
            await self._finish_failed(session_id, run_id, "forbidden", "client revoked")
            return
        resume = {"approval_id": str(parked.approval_id), "status": parked.approval_status}
        await self._supervise(session_id, run_id, Command(resume=resume), resumed=True)

    async def _supervise(self, session_id: UUID, run_id: UUID, inputs: Any, *, resumed: bool):
        task = asyncio.create_task(self._execute(session_id, run_id, inputs, resumed=resumed))
        self._runs[run_id] = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():  # the drain itself was cancelled (shutdown): stop the run too
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise
        finally:
            self._runs.pop(run_id, None)

    async def _execute(
        self, session_id: UUID, run_id: UUID, inputs: Any, *, resumed: bool = False
    ) -> None:
        answer_id = uuid7()
        started = time.perf_counter()
        ttft_ms: int | None = None
        heartbeat = asyncio.create_task(self._heartbeat(run_id))
        # act ⇄ tools takes 2 graph steps per agent step; the agent's own cap is max_steps.
        config = {
            "configurable": {"thread_id": str(session_id)},
            "recursion_limit": 4 * self.settings.max_steps + 20,
        }
        delta_base = {"run_id": str(run_id), "message_id": str(answer_id)}
        try:
            async with asyncio.timeout(self.settings.run_timeout.total_seconds()):
                async for mode, chunk in self.graph.astream(
                    inputs, config, stream_mode=["custom", "updates"]
                ):
                    if mode == "custom":
                        if "delta" in chunk:
                            if ttft_ms is None:
                                ttft_ms = _ms(started)
                            self.bus.publish_transient(
                                session_id, "message.delta", {**delta_base, "delta": chunk["delta"]}
                            )
                        elif chunk.get("reset"):
                            self.bus.publish_transient(session_id, "message.reset", delta_base)
                    elif mode == "updates":
                        for node, update in chunk.items():
                            if node.startswith("__"):  # __interrupt__: handled after the stream
                                continue
                            async with self.engine.begin() as conn:
                                await store.append_event(
                                    conn,
                                    session_id,
                                    "run.step",
                                    {
                                        "run_id": str(run_id),
                                        "node": node,
                                        **summarize_state(update or {}),
                                    },
                                )
            snapshot = await self.graph.aget_state(config)
            if snapshot.interrupts:
                await self._park(session_id, run_id, snapshot.interrupts[0].value)
            else:
                await self._finish_ok(
                    session_id, run_id, answer_id, snapshot.values,
                    None if resumed else started, ttft_ms,
                )  # fmt: skip
        except asyncio.CancelledError:
            if self._closing:  # shutdown, not the user: the next process resumes it
                await self._interrupt(session_id, run_id)
            else:
                await self._finish_failed(
                    session_id, run_id, "cancelled", None, answer_id=answer_id
                )
            raise
        except RunDrained:
            await self._interrupt(session_id, run_id)
        except TimeoutError:
            await self._finish_failed(session_id, run_id, "timeout", "the run took too long")
        except Exception as exc:
            log.exception("run.failed", run_id=str(run_id))
            code = exc.code.value if isinstance(exc, NotesAIError) else _error_code(exc)
            await self._finish_failed(session_id, run_id, code, _reason(exc), answer_id=answer_id)
        finally:
            heartbeat.cancel()
            self.bus.end_partial(session_id)

    async def _park(self, session_id: UUID, run_id: UUID, value: Any) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET status = 'waiting_approval', heartbeat_at = NULL "
                    "WHERE id = :id"
                ),
                {"id": run_id},
            )
            await store.append_event(
                conn,
                session_id,
                "run.waiting",
                {"run_id": str(run_id), "approval_id": (value or {}).get("approval_id")},
            )

    async def _finish_ok(
        self,
        session_id: UUID,
        run_id: UUID,
        answer_id: UUID,
        values: dict[str, Any],
        started: float,
        ttft_ms: int | None,
    ) -> None:
        evidence = values.get("evidence") or []
        cited = {c["chunk_id"] for c in values.get("citations") or []}
        meta: dict[str, Any] = {"route": values.get("route")}
        if values.get("changes"):
            meta["changes"] = values["changes"]
        for flag in values.get("flags") or []:
            meta[flag] = True
        if values.get("degraded"):
            meta["degraded"] = values["degraded"]
        async with self.engine.begin() as conn:
            message = await store.add_message(
                conn,
                session_id,
                "assistant",
                values.get("answer") or "",
                message_id=answer_id,
                run_id=run_id,
                citations=values.get("citations") or [],
                meta=meta,
            )
            if evidence:
                await conn.execute(
                    text(
                        """
                        INSERT INTO run_evidence (run_id, chunk_id, note_path, chunk_hash, rank,
                                                  score, cited)
                        VALUES (:run_id, :chunk_id, :path, :hash, :rank, :score, :cited)
                        ON CONFLICT DO NOTHING
                        """
                    ),
                    [
                        {
                            "run_id": run_id,
                            "chunk_id": UUID(ev["chunk_id"]),
                            "path": ev["path"],
                            "hash": ev["chunk_hash"],
                            "rank": n,
                            "score": ev["score"],
                            "cited": ev["chunk_id"] in cited,
                        }
                        for n, ev in enumerate(evidence, start=1)
                    ],
                )
            await _close_run(conn, run_id, "completed", None, started, ttft_ms, values.get("route"))
            await store.append_event(
                conn,
                session_id,
                "run.completed",
                {"run_id": str(run_id), "message_id": message["id"], "status": "completed"},
            )

    async def _finish_failed(
        self,
        session_id: UUID,
        run_id: UUID,
        code: str,
        reason: str | None,
        *,
        answer_id: UUID | None = None,
    ) -> None:
        status = "cancelled" if code == "cancelled" else "failed"
        content = CANCELLED_TEXT if status == "cancelled" else FAILED_TEXT.format(reason=reason)
        async with self.engine.begin() as conn:
            await approvals.close_pending(conn, status="expired", run_id=run_id, comment=code)
            message = await store.add_message(
                conn,
                session_id,
                "assistant",
                content,
                message_id=answer_id,
                run_id=run_id,
                status="failed",
                meta={"error_code": code},
            )
            await _close_run(conn, run_id, status, code, None, None, None)
            await store.append_event(
                conn,
                session_id,
                "run.cancelled" if status == "cancelled" else "run.failed",
                {
                    "run_id": str(run_id),
                    "message_id": message["id"],
                    "status": status,
                    "error_code": code,
                },
            )

    async def _heartbeat(self, run_id: UUID) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            with contextlib.suppress(Exception):
                async with self.engine.begin() as conn:
                    await conn.execute(
                        text("UPDATE runs SET heartbeat_at = now() WHERE id = :id"), {"id": run_id}
                    )

    # -- recovery -------------------------------------------------------------------------

    async def sweep(self, *, startup: bool = False) -> None:
        """Kick the sessions that have work no drain is doing: interrupted runs, runs whose
        process died (stale heartbeat; at startup any `running` run, since the drain only
        resumes it when it gets the session lock), parked runs whose approval was decided or
        just expired, and queued messages."""
        stale_s = 0 if startup else self.settings.run_stale_after.total_seconds()
        async with self.engine.begin() as conn:
            orphaned = (
                await conn.execute(
                    text(
                        """
                        SELECT DISTINCT session_id FROM runs
                        WHERE NOT (id = ANY(:mine))
                          AND (status = 'interrupted'
                               OR (status = 'running' AND coalesce(heartbeat_at, started_at)
                                   < now() - make_interval(secs => :stale)))
                        """
                    ),
                    {"stale": stale_s, "mine": list(self._runs)},
                )
            ).scalars()
            orphaned = list(orphaned)
            expired = await approvals.close_pending(conn, status="expired")
            decided = (
                await conn.execute(
                    text(
                        """
                        SELECT DISTINCT r.session_id FROM runs r
                        WHERE r.status = 'waiting_approval' AND NOT EXISTS (
                            SELECT 1 FROM approvals a WHERE a.run_id = r.id
                              AND a.status = 'pending')
                        """
                    )
                )
            ).scalars()
            queued = (
                await conn.execute(
                    text("SELECT DISTINCT session_id FROM messages WHERE status = 'queued'")
                )
            ).scalars()
            sessions = list({*orphaned, *decided, *queued, *(row.session_id for row in expired)})
        if orphaned:
            log.warning("run.orphaned", sessions=len(orphaned))
        for session_id in sessions:
            self.kick(session_id)

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                await self.sweep()
            except Exception:
                log.exception("run.sweep_failed")


async def _close_run(
    conn: AsyncConnection,
    run_id: UUID,
    status: str,
    error_code: str | None,
    started: float | None,
    ttft_ms: int | None,
    route: str | None,
) -> None:
    await conn.execute(
        text(
            """
            UPDATE runs SET
                status = :status, error_code = :code, ended_at = now(),
                latency_ms = coalesce(CAST(:latency AS integer),
                                     (extract(epoch FROM now() - started_at) * 1000)::integer),
                ttft_ms = CAST(:ttft AS integer), route = coalesce(CAST(:route AS text), route),
                tokens_in = (SELECT sum(tokens_in) FROM steps WHERE run_id = :id),
                tokens_out = (SELECT sum(tokens_out) FROM steps WHERE run_id = :id),
                cost_usd = (SELECT coalesce(sum(cost_usd), 0) FROM steps WHERE run_id = :id),
                gpu_seconds = (SELECT sum(gpu_seconds) FROM steps WHERE run_id = :id),
                -- Online `resolved` (§3.2): completed with every approval accepted. An undo or a
                -- thumbs-down within 24 h flips it to false later.
                resolved = (:status = 'completed' AND NOT EXISTS (
                    SELECT 1 FROM approvals a WHERE a.run_id = :id
                    AND a.status IN ('rejected', 'expired', 'stale')))
            WHERE id = :id
            """
        ),
        {
            "id": run_id,
            "status": status,
            "code": error_code,
            "latency": _ms(started) if started is not None else None,
            "ttft": ttft_ms,
            "route": route,
        },
    )


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return ErrorCode.TIMEOUT.value
    if isinstance(exc, httpx.HTTPError | ConnectionError):
        return ErrorCode.UPSTREAM_UNAVAILABLE.value
    return "internal"


def _reason(exc: Exception) -> str:
    code = exc.code.value if isinstance(exc, NotesAIError) else _error_code(exc)
    return {
        "timeout": "the model took too long",
        "upstream_unavailable": "the language model is unreachable",
    }.get(code, "an internal error")
