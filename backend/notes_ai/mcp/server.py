"""FastMCP server (§2.5, §2.9, §2.12): streamable HTTP at `/mcp`, bearer tokens per client.

It runs the same runtime as the api (tools, policy, graph, recorder, limits), so an MCP call and a
web action go through identical code. Tools:
- the registry tools 1:1 (`search_notes` … `undo_change`), with the agent's schemas. Read-before-
  edit isn't enforced (callers bring their own `read_note`), `base_hash` still is.
- `ask_notes`: a full agent turn in a session, visible live in the web UI.
- `resolve_approval`, `get_approval`, `get_run`, `list_sessions`; the resource `note://{path}`.

A gated write (approval needed) is shown to the MCP user through elicitation when the client
supports it and the token has the `approve` scope: on 2026-07-28 connections as a multi-round-trip
ask (the call returns `input_required` with a sealed `request_state`, and the client calls again
with the answer; the second leg never re-runs the tool), on older ones as a server-initiated
request. Without elicitation, or if the user dismisses it, the call waits up to
`mcp_approval_wait` for a decision in the web UI (with progress notifications), then returns
`waiting_approval`. A raw gated write has no run: its approval lives in the client's `tools`
session and is applied by whoever decides it.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import UUID

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ResourceError
from fastmcp.server.dependencies import get_context
from fastmcp.server.elicitation import handle_elicit_accept, parse_elicit_response_type
from fastmcp.tools import InputRequiredToolResult, Tool, ToolResult
from mcp import types as mt
from pydantic import PrivateAttr
from sqlalchemy import text
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from notes_ai import __version__
from notes_ai.api.security import HostOriginGuard
from notes_ai.core.config import Settings, get_settings
from notes_ai.core.db import dispose_engine, get_engine
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.health import health_report
from notes_ai.mcp.auth import NotesTokenVerifier, current_client
from notes_ai.obs import tracing
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.runtime import Runtime, runtime
from notes_ai.orchestrator.waiting import RunEnd, wait_for_run
from notes_ai.policy import check
from notes_ai.policy.clients import Client
from notes_ai.sessions import store
from notes_ai.tools import approvals
from notes_ai.tools.base import err, ok
from notes_ai.tools.registry import TOOLS, _inline_refs
from notes_ai.tools.runner import RunContext

log = get_logger(__name__)

GUARD_EXEMPT = ("/health/live",)
HEARTBEAT_S = 15
RUN_SLACK_S = 30
PREVIEW_CHARS = 4000

INSTRUCTIONS = """Notes AI: the user's Markdown notes vault.
Use search_notes / read_note / list_notes to find things, or ask_notes to let the notes agent
answer (with citations) or make changes. Edits, moves and deletes need the user's approval; the
call waits for it and may return status "waiting_approval" with a web_url where the user decides.
edit_note and delete_note need the content_hash that read_note returned, as base_hash."""

Envelope = dict[str, Any]
Reply = Envelope | mt.InputRequiredResult
DECISION_KEY = "decision"
DECISION = parse_elicit_response_type(["approve", "reject"])


class RegistryTool(Tool):
    """A registry tool exposed with its pydantic schema; calls go through the shared runner."""

    _handler: Callable[[str, dict[str, Any]], Awaitable[Reply]] = PrivateAttr()

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        reply = await self._handler(self.name, arguments)
        if isinstance(reply, mt.InputRequiredResult):
            return InputRequiredToolResult(reply)
        return _result(reply)


def _result(envelope: Envelope) -> ToolResult:
    body = json.dumps(envelope, ensure_ascii=False, default=str)
    return ToolResult(
        content=[mt.TextContent(type="text", text=body)],
        structured_content=json.loads(body),
        is_error=not envelope["ok"],
    )


def _schema(model: Any) -> dict[str, Any]:
    return _inline_refs(model.model_json_schema())


class NotesMCP:
    def __init__(self) -> None:
        self.rt: Runtime | None = None

    @property
    def runtime(self) -> Runtime:
        assert self.rt is not None, "the MCP runtime is not started"
        return self.rt

    def web_url(self, session_id: Any) -> str:
        return f"{self.runtime.settings.public_web_url.rstrip('/')}/s/{session_id}"

    # -- registry tools ---------------------------------------------------------------------

    async def call_registry(self, name: str, raw: dict[str, Any]) -> Reply:
        rt = self.runtime
        try:
            client = await current_client()
            answer = _answer(get_context())
            if answer is not None:  # the second leg of an approval prompt: don't re-run the tool
                async with rt.engine.connect() as conn:
                    row = await approvals.get(conn, UUID(answer["approval_id"]))
                if row is None or row.requested_by_client != client.id or row.tool != name:
                    raise NotesAIError(ErrorCode.INVALID_ARGS, "unknown approval in request state")
                return await self.await_change(client, approvals.to_dict(row), answer)
            rt.limits.check("tools", client.id)
            spec = TOOLS[name]
            session_id = None
            if spec.tier != "read" and client.id and check.TIER_SCOPE[spec.tier] in client.scopes:
                # Write calls (and their approvals) are recorded in the client's tools session.
                async with rt.engine.begin() as conn:
                    session_id = await store.tools_session(conn, client.id, client.name)
            rc = RunContext(client, session_id, None, read_first=False)
            outcome = await rt.tools.execute(rc, name, raw)
            if outcome.approval is None:
                return outcome.result
            return await self.await_change(client, outcome.approval)
        except NotesAIError as exc:
            return err(exc)

    async def await_change(
        self, client: Client, approval: dict[str, Any], answer: dict[str, Any] | None = None
    ) -> Reply:
        """A raw gated write: ask the MCP user, or wait for a decision elsewhere; report what
        happened. `answer` is the user's reply on the second leg of a prompt."""
        rt = self.runtime
        ctx = get_context()
        aid, sid = approval["id"], approval["session_id"]
        sub = rt.bus.subscribe(UUID(sid))
        try:
            if answer is None:
                asked = await self.prompt(ctx, client, approval, {"approval_id": aid})
                if isinstance(asked, mt.InputRequiredResult):
                    return asked
                decided = asked
            else:
                decided = await self.apply_answer(client, aid, answer)
            if decided is not None and (result := await self.approval_result(UUID(aid))):
                return result
            try:
                async with (
                    asyncio.timeout(rt.settings.mcp_approval_wait.total_seconds()),
                    self.heartbeat(ctx, f"waiting for approval: {self.web_url(sid)}"),
                ):
                    while (result := await self.approval_result(UUID(aid))) is None:
                        await sub.queue.get()
                    return result
            except TimeoutError:
                return ok(
                    {
                        "status": "waiting_approval",
                        "approval_id": aid,
                        "preview": approval["preview"],
                        "web_url": self.web_url(sid),
                        "message": "Not decided yet. The user can approve it in the web UI; "
                        "check with get_approval.",
                    }
                )
        finally:
            rt.bus.unsubscribe(sub)

    async def approval_result(self, approval_id: UUID) -> Envelope | None:
        """The outcome of a run-less approval, or None while it is pending or being applied."""
        async with self.runtime.engine.connect() as conn:
            row = await approvals.get(conn, approval_id)
            if row is None:
                return err(NotesAIError(ErrorCode.NOT_FOUND, "approval not found"))
            change = await _change_for(conn, approval_id)
        if row.status == "pending":
            return None
        if row.status == "approved":
            if change is None:
                return None
            return ok({"status": "applied", "approval_id": str(row.id), "change": change})
        if row.status == "stale":
            message = "The note changed while waiting for approval; nothing was changed."
            return err(NotesAIError(ErrorCode.CONFLICT, message))
        message = f"The approval was {row.status}; nothing was changed."
        if row.comment:
            message += f" Comment: {row.comment}"
        return {"ok": False, "error": {"code": row.status, "message": message, "retryable": False}}

    async def prompt(
        self, ctx: Context, client: Client, approval: dict[str, Any], state: dict[str, Any]
    ) -> mt.InputRequiredResult | dict[str, Any] | None:
        """Ask the MCP user to approve or reject (needs elicitation and the `approve` scope).

        On a 2026-07-28 connection this returns the `InputRequiredResult` the tool must return
        (`state` comes back sealed on the second leg). On an older one it elicits inline and
        returns the decided approval (with `result` for a run-less one). None: not possible, or
        the user dismissed it."""
        if "approve" not in client.scopes or approval.get("status", "pending") != "pending":
            return None
        wanted = mt.ClientCapabilities(elicitation=mt.ElicitationCapability())
        try:
            if not ctx.session.check_client_capability(wanted):
                return None
            if ctx._is_modern_protocol():
                request = mt.ElicitRequest(
                    params=mt.ElicitRequestFormParams(
                        message=_describe(approval), requested_schema=DECISION.schema
                    )
                )
                return mt.InputRequiredResult(
                    input_requests={DECISION_KEY: request}, request_state=json.dumps(state)
                )
            answer = await ctx.elicit(_describe(approval), ["approve", "reject"])
        except Exception as exc:  # the client can't elicit after all: fall back to waiting
            log.info("mcp.elicit_failed", error=str(exc)[:200])
            return None
        if answer.action != "accept":
            return None
        return await self.apply_answer(client, approval["id"], {"decision": answer.data})

    async def apply_answer(
        self, client: Client, approval_id: str, answer: dict[str, Any]
    ) -> dict[str, Any] | None:
        if answer.get("decision") not in ("approve", "reject"):
            return None  # dismissed: wait for a decision elsewhere
        try:
            return await self.runtime.orchestrator.decide(
                UUID(approval_id), answer["decision"], client, "via MCP elicitation"
            )
        except NotesAIError:  # decided elsewhere meanwhile
            return None

    @asynccontextmanager
    async def heartbeat(self, ctx: Context, message: str) -> AsyncIterator[None]:
        """Progress notifications while waiting, so the client shows why the call is open."""

        async def beat() -> None:
            n = 0
            while True:
                n += 1
                with contextlib.suppress(Exception):
                    await ctx.report_progress(n, message=message)
                await asyncio.sleep(HEARTBEAT_S)

        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # -- agent and session tools -----------------------------------------------------------

    async def ask_notes(self, ctx: Context, message: str, session_id: str | None) -> Reply:
        rt = self.runtime
        try:
            client = await current_client()
            client.require("read", "sessions")
            answer = _answer(ctx)
            if answer is not None:  # second leg of an approval prompt: continue that run
                sid = UUID(answer["session_id"])
            else:
                async with rt.engine.begin() as conn:
                    if session_id:
                        sid = UUID(session_id)
                        if await store.get_session(conn, sid) is None:
                            raise NotesAIError(ErrorCode.NOT_FOUND, "session not found")
                    else:
                        sid = UUID((await store.create_session(conn, client.id))["id"])
            sub = rt.bus.subscribe(sid)
            try:
                steps = 0

                async def progress(event: dict[str, Any]) -> None:
                    nonlocal steps
                    payload = event.get("payload") or {}
                    note = {
                        "run.step": lambda: f"step: {payload.get('node')}",
                        "tool.started": lambda: f"tool: {payload.get('tool')}",
                        "run.waiting": lambda: f"waiting for approval: {self.web_url(sid)}",
                    }.get(event["type"])
                    if note is not None:
                        steps += 1
                        with contextlib.suppress(Exception):
                            await ctx.report_progress(steps, message=note())

                approval_wait = rt.settings.mcp_approval_wait.total_seconds()
                run_wait = rt.settings.run_timeout.total_seconds() + RUN_SLACK_S

                async def follow(**target: Any) -> RunEnd | None:
                    """Wait up to `mcp_approval_wait` for the run to (re)start (it may queue
                    behind another run or wait for an approval), then up to its run_timeout."""
                    try:
                        async with (
                            asyncio.timeout(approval_wait) as deadline,
                            self.heartbeat(ctx, f"waiting; open {self.web_url(sid)}"),
                        ):

                            async def on_event(event: dict[str, Any]) -> None:
                                if event["type"] == "run.started":
                                    loop = asyncio.get_running_loop()
                                    deadline.reschedule(loop.time() + run_wait)
                                await progress(event)

                            return await wait_for_run(sub, on_event=on_event, **target)
                    except TimeoutError:
                        return None

                if answer is not None:
                    await self.apply_answer(client, answer["approval_id"], answer)
                    end = await self.current_end(answer["run_id"]) or await follow(
                        run_id=answer["run_id"]
                    )
                    asked = True
                else:
                    submitted = await rt.orchestrator.submit(sid, client, message)
                    end = await follow(message_id=submitted.message["id"])
                    asked = False
                if end is None and answer is not None:
                    end = RunEnd("waiting_approval", answer["run_id"])
                elif end is None:
                    return ok(
                        {
                            "status": "queued",
                            "session_id": str(sid),
                            "message_id": submitted.message["id"],
                            "web_url": self.web_url(sid),
                        }
                    )
                while end.status == "waiting_approval":
                    row = None
                    if end.approval_id:
                        async with rt.engine.connect() as conn:
                            row = await approvals.get(conn, UUID(end.approval_id))
                    if row is not None and not asked:
                        asked = True
                        state = {
                            "approval_id": str(row.id),
                            "run_id": end.run_id,
                            "session_id": str(sid),
                        }
                        prompted = await self.prompt(ctx, client, approvals.to_dict(row), state)
                        if isinstance(prompted, mt.InputRequiredResult):
                            return prompted
                    resumed = await follow(run_id=end.run_id)
                    if resumed is None:
                        break
                    end = resumed
            finally:
                rt.bus.unsubscribe(sub)
            return ok(await self.run_summary(UUID(end.run_id or "")))
        except NotesAIError as exc:
            return err(exc)

    async def current_end(self, run_id: str) -> RunEnd | None:
        """The run's end if it already ended (e.g. decided elsewhere before the second leg)."""
        async with self.runtime.engine.connect() as conn:
            status = (
                await conn.execute(text("SELECT status FROM runs WHERE id = :id"), {"id": run_id})
            ).scalar_one_or_none()
        return RunEnd(status, run_id) if status in ("completed", "failed", "cancelled") else None

    async def run_summary(self, run_id: UUID, client: Client | None = None) -> dict[str, Any]:
        async with self.runtime.engine.connect() as conn:
            run = (
                await conn.execute(
                    text(
                        "SELECT id, session_id, client_id, status, route, error_code, started_at, "
                        "ended_at FROM runs WHERE id = :id"
                    ),
                    {"id": run_id},
                )
            ).first()
            if run is None:
                raise NotesAIError(ErrorCode.NOT_FOUND, "run not found")
            if (
                client is not None
                and "sessions" not in client.scopes
                and run.client_id != client.id
            ):
                raise NotesAIError(ErrorCode.FORBIDDEN, "client lacks scope: sessions")
            answer = (
                await conn.execute(
                    text(
                        "SELECT id, content, citations, meta FROM messages WHERE run_id = :id "
                        "AND role = 'assistant' ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"id": run_id},
                )
            ).first()
            pending = await approvals.list_(conn, status="pending", session_id=run.session_id)
        return {
            "status": run.status,
            "run_id": str(run.id),
            "session_id": str(run.session_id),
            "route": run.route,
            "error_code": run.error_code,
            "answer": answer.content if answer else None,
            "citations": [
                {k: c.get(k) for k in ("n", "path", "heading_path", "line_start", "line_end")}
                for c in (answer.citations or [])
            ]
            if answer
            else [],
            "flags": sorted(k for k, v in (answer.meta or {}).items() if v is True)
            if answer
            else [],
            "pending_approvals": [
                {k: a.get(k) for k in ("id", "tool", "preview", "status", "expires_at")}
                for a in pending
                if a.get("run_id") == str(run.id)
            ],
            "web_url": self.web_url(run.session_id),
        }

    async def resolve_approval(
        self, approval_id: str, decision: str, comment: str | None
    ) -> Envelope:
        try:
            client = await current_client()
            approval = await self.runtime.orchestrator.decide(
                UUID(approval_id), decision, client, comment
            )
            return ok(approval)
        except NotesAIError as exc:
            return err(exc)

    async def get_approval(self, approval_id: str) -> Envelope:
        try:
            client = await current_client()
            async with self.runtime.engine.connect() as conn:
                row = await approvals.get(conn, UUID(approval_id))
                if row is None:
                    raise NotesAIError(ErrorCode.NOT_FOUND, "approval not found")
                if "sessions" not in client.scopes and row.requested_by_client != client.id:
                    raise NotesAIError(ErrorCode.FORBIDDEN, "client lacks scope: sessions")
                change = await _change_for(conn, row.id)
            return ok({**approvals.to_dict(row), "change": change, "web_url": self.web_url(
                row.session_id)})  # fmt: skip
        except NotesAIError as exc:
            return err(exc)

    async def get_run(self, run_id: str) -> Envelope:
        try:
            client = await current_client()
            return ok(await self.run_summary(UUID(run_id), client))
        except NotesAIError as exc:
            return err(exc)

    async def list_sessions(self, status: str, limit: int) -> Envelope:
        try:
            client = await current_client()
            client.require("sessions")
            async with self.runtime.engine.connect() as conn:
                sessions = await store.list_sessions(conn, status=status, limit=limit)
            return ok({"sessions": sessions})
        except NotesAIError as exc:
            return err(exc)

    async def read_resource(self, path: str) -> str:
        rt = self.runtime
        try:
            client = await current_client()
            client.require("read")
            rt.limits.check("tools", client.id)
            ctx = rt.tools.context(RunContext(client, None, None, read_first=False))
            note = await asyncio.to_thread(ctx.vault.read, path, ctx.scope)
        except NotesAIError as exc:
            raise ResourceError(f"{exc.code.value}: {exc.message}") from exc
        return note.text


async def _change_for(conn: Any, approval_id: UUID) -> dict[str, Any] | None:
    row = (
        await conn.execute(
            text(
                "SELECT change_id, reason, note_path, new_path, after_hash FROM note_versions "
                "WHERE approval_id = :id ORDER BY created_at DESC LIMIT 1"
            ),
            {"id": approval_id},
        )
    ).first()
    if row is None:
        return None
    return {
        "change_id": str(row.change_id),
        "reason": row.reason,
        "path": row.note_path,
        "new_path": row.new_path,
        "content_hash": row.after_hash,
    }


def _answer(ctx: Context) -> dict[str, Any] | None:
    """On the second leg of an approval prompt: our (sealed, so untampered) state plus the user's
    decision (None if they declined or cancelled)."""
    if not ctx.request_state:
        return None
    state = json.loads(ctx.request_state)
    reply = (ctx.input_responses or {}).get(DECISION_KEY)
    decision = None
    if isinstance(reply, mt.ElicitResult) and reply.action == "accept":
        decision = handle_elicit_accept(DECISION, reply.content).data
    return {**state, "decision": decision}


def _describe(approval: dict[str, Any]) -> str:
    """The code-computed effect of the change, for the elicitation prompt."""
    p = approval.get("preview") or {}
    target = p.get("path", "")
    if p.get("new_path"):
        target += f" → {p['new_path']}"
    lines = [f"Notes AI wants to run {approval.get('tool')} on {target}. Approve?"]
    if p.get("diff"):
        lines.append(str(p["diff"])[:PREVIEW_CHARS])
    elif p.get("content"):
        lines.append("Content:\n" + str(p["content"])[:PREVIEW_CHARS])
    if p.get("backlinks"):
        lines.append("Linked from (not rewritten): " + ", ".join(p["backlinks"][:20]))
    return "\n\n".join(lines)


def build_server(settings: Settings | None = None, **runtime_overrides: Any) -> FastMCP:
    """`runtime_overrides` (models, searcher) let tests run the real server with fake models."""
    app = NotesMCP()

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[dict[str, Any]]:
        log.info("mcp.startup", version=__version__)
        # Real models (no test overrides): also run the retention job.
        background = "models" not in runtime_overrides
        async with runtime(
            settings or get_settings(), get_engine(), service="mcp", background=background,
            **runtime_overrides,
        ) as rt:  # fmt: skip
            app.rt = rt
            yield {"runtime": rt}
        app.rt = None
        await dispose_engine()
        log.info("mcp.shutdown")

    server = FastMCP(
        name="notes-ai",
        version=__version__,
        instructions=INSTRUCTIONS,
        auth=NotesTokenVerifier(),
        lifespan=lifespan,
    )

    for spec in TOOLS.values():
        tool = RegistryTool(
            name=spec.name,
            description=spec.description,
            parameters=_schema(spec.input_model),
            annotations=mt.ToolAnnotations(
                readOnlyHint=spec.tier == "read",
                destructiveHint=spec.tier == "destructive",
                idempotentHint=spec.idempotent,
                openWorldHint=False,
            ),
        )
        tool._handler = app.call_registry
        server.add_tool(tool)

    @server.tool(annotations=mt.ToolAnnotations(openWorldHint=False))
    async def ask_notes(
        message: str, ctx: Context, session_id: str | None = None
    ) -> Envelope | mt.InputRequiredResult:
        """Ask the notes agent: it searches, answers with [n] citations, and can create or change
        notes (changes may need the user's approval). Pass session_id to continue a session.
        Returns the answer, its citations and any pending approvals."""
        return await app.ask_notes(ctx, message, session_id)

    @server.tool(annotations=mt.ToolAnnotations(idempotentHint=True, openWorldHint=False))
    async def resolve_approval(
        approval_id: str, decision: Literal["approve", "reject"], comment: str | None = None
    ) -> Envelope:
        """Approve or reject a pending change (needs the approve scope)."""
        return await app.resolve_approval(approval_id, decision, comment)

    @server.tool(annotations=mt.ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def get_approval(approval_id: str) -> Envelope:
        """The status of an approval, its preview, and the change it made once applied."""
        return await app.get_approval(approval_id)

    @server.tool(annotations=mt.ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def get_run(run_id: str) -> Envelope:
        """The status of an agent run, its answer and citations, and pending approvals."""
        return await app.get_run(run_id)

    @server.tool(annotations=mt.ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def list_sessions(
        status: Literal["active", "archived"] = "active", limit: int = 20
    ) -> Envelope:
        """Chat sessions, most recently updated first (shared with the web UI)."""
        return await app.list_sessions(status, max(1, min(limit, 100)))

    @server.resource("note://{path*}", mime_type="text/markdown")
    async def note(path: str) -> str:
        """A note's Markdown, by vault-relative path (scope-checked)."""
        return await app.read_resource(path)

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        report = await health_report(get_settings(), vault_mode="rw")
        return JSONResponse(report, status_code=503 if report["status"] == "down" else 200)

    @server.custom_route("/health/live", methods=["GET"])
    async def live(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return server


def create_app(settings: Settings | None = None, **runtime_overrides: Any):
    settings = settings or get_settings()
    guard = Middleware(
        HostOriginGuard,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
        exempt_paths=GUARD_EXEMPT,
    )
    app = build_server(settings, **runtime_overrides).http_app(
        path="/mcp", transport="streamable-http", middleware=[guard]
    )
    tracing.instrument(app)
    return app
