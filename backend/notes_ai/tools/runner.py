"""Runs one agent tool call (§2.7 `tools` node): validate → permission → run limits → prepare →
policy → apply now, or open an approval and let the graph interrupt.

Deterministic guards that don't depend on the LLM live here:
- the write cap (`max_writes` per run, proposals included);
- read-before-edit: `edit_note` / `delete_note` need a `base_hash` that `read_note` returned in
  this run, so the model has seen exactly the bytes it changes;
- every call writes a `steps` + `tool_calls` row and `tool.started` / `tool.completed` events;
- timeouts (§4.1): read tools and `prepare` get `tool_timeout`, and read tools are retried on
  retryable errors. `apply` has no timeout and is shielded from cancellation (cancelling it after
  the file was replaced would desync the file and the database; the DB statement timeout bounds
  it); shutdown waits for it (`wait_writes`). It is never retried.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import args_hash
from notes_ai.core.retry import RetryPolicy, retrying
from notes_ai.orchestrator.recorder import NullRecorder, Recorder
from notes_ai.policy import check
from notes_ai.policy.clients import Client
from notes_ai.sessions import store
from notes_ai.tools import approvals, write
from notes_ai.tools.base import Grant, ToolContext, err, ok
from notes_ai.tools.registry import READ_TOOLS, TOOLS
from notes_ai.vault import guard
from notes_ai.vault.fs import VaultFS

READ_FIRST = ("edit_note", "delete_note")
WRITE_DRAIN_S = 15.0


@dataclass
class RunContext:
    """What the graph knows about the run making the call."""

    client: Client
    session_id: UUID | None
    run_id: UUID | None
    read_hashes: dict[str, str] = field(default_factory=dict)
    write_count: int = 0
    # The agent must read_note before edit/delete. MCP callers bring their own read (§2.6);
    # base_hash is still required and re-validated at apply.
    read_first: bool = True
    # `tool:args_hash:error_code` → count, from the graph: a repeated call is a retry (`attempt`).
    failures: dict[str, int] = field(default_factory=dict)

    def attempt(self, tool: str, ah: str) -> int:
        prefix = f"{tool}:{ah}:"
        return 1 + sum(n for key, n in self.failures.items() if key.startswith(prefix))


@dataclass
class ToolOutcome:
    tool: str
    result: dict[str, Any]  # the envelope {ok, data | error}
    args_hash: str | None = None
    approval: dict[str, Any] | None = None  # set: waiting for this approval
    evidence: list[dict[str, Any]] = field(default_factory=list)
    hashes: dict[str, str | None] = field(default_factory=dict)  # path → hash now (None: gone)
    change: dict[str, Any] | None = None
    counts_write: bool = False

    @property
    def error_code(self) -> str | None:
        return None if self.result["ok"] else self.result["error"]["code"]


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for e in exc.errors()[:5]:
        loc = ".".join(str(x) for x in e["loc"]) or "arguments"
        parts.append(f"{loc}: {e['msg']}")
    return "; ".join(parts)


class ToolRunner:
    def __init__(
        self,
        engine: AsyncEngine,
        vault: VaultFS,
        settings: Settings,
        searcher: Any,
        recorder: Recorder | None = None,
    ):
        self.engine = engine
        self.vault = vault
        self.settings = settings
        self.searcher = searcher
        self.recorder = recorder or NullRecorder()
        self.retry = RetryPolicy.from_settings(settings)
        self._writes: set[asyncio.Task[Any]] = set()

    async def _apply(self, ctx: ToolContext, proposal: Any, grant: Grant | None) -> Any:
        """`write.apply`, run to completion even if the run is cancelled meanwhile."""
        task = asyncio.create_task(write.apply(ctx, proposal, grant))
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)
        return await asyncio.shield(task)

    async def wait_writes(self) -> None:
        """Shutdown: let in-flight writes finish (bounded by the DB statement timeout)."""
        if self._writes:
            await asyncio.wait(list(self._writes), timeout=WRITE_DRAIN_S)

    async def _timed(self, fn, *args):
        timeout = self.settings.tool_timeout.total_seconds()
        try:
            return await asyncio.wait_for(fn(*args), timeout)
        except TimeoutError:
            message = f"the tool took longer than {timeout:g} s"
            raise NotesAIError(ErrorCode.TIMEOUT, message) from None

    def context(self, rc: RunContext) -> ToolContext:
        return ToolContext(
            self.engine, self.vault, self.settings, rc.client, rc.session_id, rc.run_id,
            self.searcher,
        )  # fmt: skip

    async def _event(self, rc: RunContext, type_: str, payload: dict[str, Any]) -> None:
        if rc.session_id is None:
            return
        async with self.engine.begin() as conn:
            run_id = str(rc.run_id) if rc.run_id else None
            await store.append_event(conn, rc.session_id, type_, {"run_id": run_id, **payload})

    async def execute(self, rc: RunContext, name: str, raw_args: dict[str, Any]) -> ToolOutcome:
        spec = TOOLS.get(name)
        run_id = str(rc.run_id) if rc.run_id else None
        async with self.recorder.step(run_id, "tool", name, raw_args) as step:
            await self._event(rc, "tool.started", {"tool": name})
            outcome = await self._execute(rc, name, raw_args, step)
            step.output = outcome.result
            step.tool_call = {
                "tool": name if spec else f"unknown:{name}"[:100],
                "args": raw_args,
                "args_hash": outcome.args_hash,
                "result_status": "ok" if outcome.result["ok"] else "error",
                "error_code": outcome.error_code,
            }
            await self._event(rc, "tool.completed", _event_payload(outcome))
        return outcome

    async def _execute(self, rc: RunContext, name: str, raw: dict[str, Any], step) -> ToolOutcome:
        spec = TOOLS.get(name)
        if spec is None:
            known = ", ".join(TOOLS)
            return ToolOutcome(
                name, err(NotesAIError(ErrorCode.INVALID_ARGS, f"unknown tool; use one of {known}"))
            )
        try:
            args = spec.input_model.model_validate(raw)
        except ValidationError as exc:
            message = _validation_message(exc)
            return ToolOutcome(name, err(NotesAIError(ErrorCode.INVALID_ARGS, message)))
        canonical = args.model_dump(mode="json", exclude_none=True)
        ah = args_hash(name, canonical)
        step.attempt = rc.attempt(name, ah)
        ctx = self.context(rc)
        try:
            if spec.tier == "read":
                rc.client.require("read")
                data = await retrying(
                    lambda: self._timed(READ_TOOLS[name], ctx, args), self.retry, what=name
                )
                return _read_outcome(name, ah, data)
            return await self._write(rc, ctx, name, args, canonical, ah, step)
        except NotesAIError as exc:
            return ToolOutcome(name, err(exc), ah, counts_write=spec.tier != "read")

    async def _write(self, rc, ctx, name, args, canonical, ah, step) -> ToolOutcome:
        spec = TOOLS[name]
        if rc.write_count >= self.settings.max_writes:
            raise NotesAIError(
                ErrorCode.FORBIDDEN,
                f"this run already made {self.settings.max_writes} writes, the limit. Tell the "
                "user what is left and let them ask again.",
            )
        if check.TIER_SCOPE[spec.tier] not in rc.client.scopes:
            await self._deny(ctx, name, canonical.get("path"), ah, "missing scope")
            raise NotesAIError(
                ErrorCode.FORBIDDEN, f"client lacks scope: {check.TIER_SCOPE[spec.tier]}"
            )
        if name in READ_FIRST and rc.read_first:
            path = guard.normalize(canonical["path"])
            if rc.read_hashes.get(path) != canonical["base_hash"]:
                raise NotesAIError(
                    ErrorCode.INVALID_ARGS,
                    f"call read_note on {path} first and pass the content_hash it returns as "
                    "base_hash",
                )
        if (data := await write.replayed(ctx, name, canonical)) is not None:
            step.decision = {"deduped": True}
            return _write_outcome(name, write.replay_key(name, canonical), data)
        proposal = await self._timed(write.prepare, ctx, name, args)
        decision = check.decide(rc.client, proposal.tier, proposal.paths, self.settings)
        step.decision = decision.to_dict()
        if decision.outcome == "deny":
            await self._deny(ctx, name, proposal.paths[0], proposal.args_hash, decision.reason)
            raise NotesAIError(ErrorCode.FORBIDDEN, decision.reason)
        if decision.outcome == "approve":
            # A run-less approval (a raw MCP call) is applied by whoever decides it.
            if rc.session_id is None:
                raise NotesAIError(ErrorCode.FORBIDDEN, f"{name} needs approval")
            async with self.engine.begin() as conn:
                if reason := await write.writes_disabled_reason(conn, ctx):
                    raise NotesAIError(ErrorCode.FORBIDDEN, f"writes are disabled: {reason}")
                approval = await approvals.create(
                    conn,
                    proposal,
                    run_id=rc.run_id,
                    session_id=rc.session_id,
                    client_id=rc.client.id,
                    ttl=self.settings.approval_ttl,
                )
            result = ok({"status": "waiting_approval", "approval_id": approval["id"]})
            return ToolOutcome(name, result, proposal.args_hash, approval, counts_write=True)
        data = await self._apply(ctx, proposal, None)
        return _write_outcome(name, proposal.args_hash, data)

    async def _deny(self, ctx: ToolContext, name: str, path: str | None, ah: str, why: str) -> None:
        async with self.engine.begin() as conn:
            await write.audit(
                conn, ctx, action=name, outcome="denied", target_path=path, args_hash_=ah
            )

    async def resolve(self, rc: RunContext, approval_id: UUID) -> ToolOutcome:
        """After the interrupt: apply an approved change (re-validated), or report the decision."""
        async with self.engine.connect() as conn:
            row = await approvals.get(conn, approval_id)
        if row is None:
            e = NotesAIError(ErrorCode.NOT_FOUND, "approval not found")
            return ToolOutcome("unknown", err(e))
        name = row.tool
        run_id = str(rc.run_id) if rc.run_id else None
        async with self.recorder.step(run_id, "tool", name, {"approval_id": str(row.id)}) as step:
            step.decision = {"approval": row.status, "decided_by": str(row.decided_by_client)}
            if row.status == "approved":
                proposal = write.proposal_from_approval(row)
                try:
                    data = await self._apply(self.context(rc), proposal, Grant(approval_id=row.id))
                    outcome = _write_outcome(name, row.args_hash, data)
                except NotesAIError as exc:
                    if exc.code == ErrorCode.CONFLICT:
                        exc = NotesAIError(
                            ErrorCode.CONFLICT,
                            f"{exc.message} The approval is now stale; nothing was changed.",
                        )
                    outcome = ToolOutcome(name, err(exc), row.args_hash)
            else:
                outcome = ToolOutcome(name, _not_approved(row), row.args_hash)
            step.output = outcome.result
            step.tool_call = {
                "tool": name,
                "args": {"approval_id": str(row.id)},
                "args_hash": row.args_hash,
                "result_status": "ok" if outcome.result["ok"] else "error",
                "error_code": outcome.error_code,
            }
            await self._event(
                rc, "tool.completed", {**_event_payload(outcome), "approval_id": str(row.id)}
            )
        return outcome


def _not_approved(row: Any) -> dict[str, Any]:
    what = {"rejected": "rejected", "expired": "expired before anyone approved it"}.get(
        row.status, row.status
    )
    message = f"The user {what} this change; nothing was changed."
    if row.status != "rejected":
        message = f"The approval {what}; nothing was changed."
    if row.comment:
        message += f" Their comment: {row.comment}"
    return {"ok": False, "error": {"code": row.status, "message": message, "retryable": False}}


def _read_outcome(name: str, ah: str, data: dict[str, Any]) -> ToolOutcome:
    out = ToolOutcome(name, ok(data), ah, evidence=list(data.get("chunks") or []))
    if name == "read_note":
        out.hashes[data["path"]] = data["content_hash"]
    return out


def _write_outcome(name: str, ah: str, data: dict[str, Any]) -> ToolOutcome:
    out = ToolOutcome(name, ok(data), ah, change=write.change_summary(name, data))
    out.counts_write = True
    if data.get("new_path"):
        out.hashes[data["path"]] = None
        out.hashes[data["new_path"]] = data.get("content_hash")
    elif data.get("trashed"):
        out.hashes[data["path"]] = None
    elif data.get("content_hash"):
        out.hashes[data["path"]] = data["content_hash"]
    return out


def _event_payload(outcome: ToolOutcome) -> dict[str, Any]:
    payload: dict[str, Any] = {"tool": outcome.tool, "ok": outcome.result["ok"]}
    if outcome.error_code:
        payload["error_code"] = outcome.error_code
    if outcome.approval:
        payload["approval_id"] = outcome.approval["id"]
    if outcome.change:
        payload["change"] = outcome.change
    return payload
