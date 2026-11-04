"""M4 acceptance over real HTTP: the MCP app is served by uvicorn on a free port and called with
FastMCP's client and a bearer token. A second runtime in the same test plays the `api` process
(the web UI): it watches the feed and decides approvals, so the cross-process paths (NOTIFY,
resume in another process, run-less approvals applied by the decider) are exercised."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import uvicorn
from fastmcp import Client as McpClient
from sqlalchemy import text

from notes_ai.mcp.server import create_app
from notes_ai.orchestrator.runtime import runtime
from notes_ai.policy import clients
from notes_ai.tools import approvals
from tests.integration.test_chat import searcher
from tests.integration.test_writes import (
    GROCERIES,
    TABLE,
    h,
    make_client,
    models,
    one,
    rows,
    vaulted,  # noqa: F401  (fixture)
)
from tests.unit.test_act_graph import call, says


@asynccontextmanager
async def serve(settings, engine, m=None):
    app = create_app(settings, models=m or models(), searcher=searcher(engine, settings))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, lifespan="on")
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task


def tweak(settings, **overrides):
    """A validated copy (durations parse), unlike `model_copy`."""
    return type(settings).model_validate({**settings.model_dump(), **overrides})


async def token_for(engine, *scopes: str, **kw: Any) -> tuple[UUID, str]:
    async with engine.begin() as conn:
        row, token = await clients.create_client(
            conn, name="claude-code", scopes=list(scopes), **kw
        )
    return UUID(row["id"]), token


async def call_tool(url, token, name, args=None, **client_kw) -> dict[str, Any]:
    async with McpClient(url, auth=token, **client_kw) as c:
        res = await c.call_tool(name, args or {}, raise_on_error=False)
    return res.structured_content


async def pending(engine):
    """The first pending approval, once one exists."""
    async with asyncio.timeout(10):
        while True:
            found = await rows(engine, "SELECT * FROM approvals WHERE status = 'pending'")
            if found:
                return found[0]
            await asyncio.sleep(0.05)


async def test_read_only_token_is_denied_writes(engine, vault: Path, vaulted):  # noqa: F811
    cid, token = await token_for(engine, "read", "sessions")
    async with serve(vaulted, engine) as url:
        found = await call_tool(url, token, "search_notes", {"query": "milk"})
        assert found["ok"] and found["data"]["chunks"][0]["path"] == "Lists/Groceries.md"
        denied = await call_tool(
            url, token, "create_note", {"path": "Ideas/New.md", "content": "# New\n"}
        )
        edit = await call_tool(
            url,
            token,
            "edit_note",
            {"path": "Lists/Groceries.md", "base_hash": h(GROCERIES), "new_content": TABLE},
        )
    assert denied["ok"] is False and denied["error"]["code"] == "forbidden"
    assert edit["ok"] is False and edit["error"]["code"] == "forbidden"
    assert not (vault / "Ideas/New.md").exists()
    assert (vault / "Lists/Groceries.md").read_text() == GROCERIES
    audit = await rows(
        engine, "SELECT action, outcome FROM audit_log WHERE actor_client_id = :c", c=cid
    )
    assert {(a.action, a.outcome) for a in audit} == {
        ("create_note", "denied"),
        ("edit_note", "denied"),
    }


async def test_token_can_search_create_and_read_resources(engine, vault: Path, vaulted):  # noqa: F811
    cid, token = await token_for(engine, "read", "create", "sessions", path_deny=["Ideas/Old.md"])
    async with serve(vaulted, engine) as url:
        created = await call_tool(
            url, token, "create_note", {"path": "Ideas/MCP.md", "content": "# From MCP\n"}
        )
        async with McpClient(url, auth=token) as c:
            [body] = await c.read_resource("note://Lists/Groceries.md")
            with pytest.raises(Exception, match="outside"):
                await c.read_resource("note://Ideas/Old.md")
            names = {t.name for t in await c.list_tools()}
        with pytest.raises(Exception):  # noqa: B017 - unknown token: 401 before MCP starts
            await call_tool(url, "nai_not-a-token", "search_notes", {"query": "x"})
        async with engine.begin() as conn:
            await clients.revoke_client(conn, cid)
        with pytest.raises(Exception):  # noqa: B017
            await call_tool(url, token, "search_notes", {"query": "x"})
    assert created["ok"], created
    assert (vault / "Ideas/MCP.md").read_text() == "# From MCP\n"
    assert body.text == GROCERIES
    assert {"ask_notes", "resolve_approval", "get_run", "get_approval", "list_sessions"} <= names
    audit = await one(
        engine,
        "SELECT * FROM audit_log WHERE actor_client_id = :c AND action = 'create_note'",
        c=cid,
    )
    assert audit.outcome == "applied" and audit.target_path == "Ideas/MCP.md"
    # The write was recorded in the client's tools session, visible in the web UI.
    session = await one(engine, "SELECT * FROM sessions WHERE origin_client_id = :c", c=cid)
    assert session.kind == "tools" and session.title == "claude-code · MCP tools"


async def test_ask_notes_session_appears_live_in_the_web_feed(engine, vault: Path, vaulted):  # noqa: F811
    _, token = await token_for(engine, "read", "sessions")
    async with (
        runtime(vaulted, engine, models=models(), searcher=searcher(engine, vaulted)) as api,
        serve(vaulted, engine, models(says("You have a groceries list."))) as url,
    ):
        feed = api.bus.subscribe_all()
        result = await call_tool(url, token, "ask_notes", {"message": "what lists do I have?"})
        assert result["ok"], result
        data = result["data"]
        assert data["status"] == "completed" and data["answer"] == "You have a groceries list."
        seen: list[tuple[str, str]] = []
        async with asyncio.timeout(5):
            while ("run.completed", data["session_id"]) not in seen:
                event = await feed.queue.get()
                seen.append((event["type"], event["session_id"]))
    assert ("session.created", data["session_id"]) in seen
    assert ("run.started", data["session_id"]) in seen
    assert data["web_url"].endswith(f"/s/{data['session_id']}")


def edit_script():
    return models(
        says("", call("read_note", path="Lists/Groceries.md")),
        says(
            "",
            call("edit_note", path="Lists/Groceries.md", base_hash=h(GROCERIES), new_content=TABLE),
        ),
    )


async def test_approval_in_web_ui_completes_the_mcp_call(engine, vault: Path, vaulted):  # noqa: F811
    web = await make_client(engine)
    _, token = await token_for(engine, "read", "modify", "sessions")  # no approve: no elicitation
    # The run parks in the mcp process and resumes in the api process, which decides it.
    async with (
        runtime(
            vaulted, engine, models=models(says("Converted to a table.")),
            searcher=searcher(engine, vaulted),
        ) as api,
        serve(vaulted, engine, edit_script()) as url,
    ):  # fmt: skip
        asking = asyncio.create_task(
            call_tool(url, token, "ask_notes", {"message": "convert the groceries to a table"})
        )
        approval = await pending(engine)
        assert approval.tool == "edit_note" and approval.run_id is not None
        await api.orchestrator.decide(approval.id, "approve", web)
        result = await asyncio.wait_for(asking, 20)
    assert result["ok"], result
    assert result["data"]["status"] == "completed"
    assert result["data"]["answer"] == "Converted to a table."
    assert (vault / "Lists/Groceries.md").read_text() == TABLE
    row = await one(engine, "SELECT * FROM approvals WHERE id = :id", id=approval.id)
    assert row.status == "approved" and row.decided_by_client == web.id


async def test_ask_notes_returns_waiting_approval_after_the_wait(engine, vault: Path, vaulted):  # noqa: F811
    _, token = await token_for(engine, "read", "modify", "sessions")
    settings = tweak(vaulted, mcp_approval_wait=1)
    async with serve(settings, engine, edit_script()) as url:
        result = await call_tool(url, token, "ask_notes", {"message": "make it a table"})
        assert result["ok"], result
        data = result["data"]
        assert data["status"] == "waiting_approval"
        [waiting] = data["pending_approvals"]
        assert waiting["tool"] == "edit_note" and "+| milk |" in waiting["preview"]["diff"]
        run = await call_tool(url, token, "get_run", {"run_id": data["run_id"]})
    assert run["data"]["status"] == "waiting_approval"
    assert (vault / "Lists/Groceries.md").read_text() == GROCERIES


EDIT = {"path": "Lists/Groceries.md", "base_hash": h(GROCERIES), "new_content": TABLE}


async def test_raw_edit_waits_and_the_web_decision_applies_it(engine, vault: Path, vaulted):  # noqa: F811
    web = await make_client(engine)
    cid, token = await token_for(engine, "read", "modify", "sessions")
    async with (
        runtime(vaulted, engine, models=models(), searcher=searcher(engine, vaulted)) as api,
        serve(vaulted, engine) as url,
    ):
        editing = asyncio.create_task(call_tool(url, token, "edit_note", EDIT))
        approval = await pending(engine)
        assert approval.run_id is None and approval.requested_by_client == cid
        decided = await api.orchestrator.decide(approval.id, "approve", web)
        result = await asyncio.wait_for(editing, 10)
        got = await call_tool(url, token, "get_approval", {"approval_id": str(approval.id)})
    assert decided["result"]["ok"], decided
    assert result["ok"] and result["data"]["status"] == "applied", result
    assert result["data"]["change"]["path"] == "Lists/Groceries.md"
    assert got["data"]["status"] == "approved" and got["data"]["change"]["reason"] == "edit"
    assert (vault / "Lists/Groceries.md").read_text() == TABLE
    session = await one(engine, "SELECT kind FROM sessions WHERE id = :s", s=approval.session_id)
    assert session.kind == "tools"
    audit = await one(
        engine,
        "SELECT * FROM audit_log WHERE approval_id = :a AND action = 'edit_note'",
        a=approval.id,
    )
    assert audit.actor_client_id == cid and audit.approved_by_client_id == web.id


async def test_raw_edit_goes_stale_when_the_file_changes(engine, vault: Path, vaulted):  # noqa: F811
    web = await make_client(engine)
    _, token = await token_for(engine, "read", "modify", "sessions")
    settings = tweak(vaulted, mcp_approval_wait=0.5)
    async with (
        runtime(settings, engine, models=models(), searcher=searcher(engine, settings)) as api,
        serve(settings, engine) as url,
    ):
        result = await call_tool(url, token, "edit_note", EDIT)
        assert result["data"]["status"] == "waiting_approval", result
        (vault / "Lists/Groceries.md").write_text("# Groceries\n\n- edited elsewhere\n")
        decided = await api.orchestrator.decide(UUID(result["data"]["approval_id"]), "approve", web)
    assert decided["result"]["error"]["code"] == "conflict"
    row = await one(engine, "SELECT status FROM approvals WHERE id = :id", id=decided["id"])
    assert row.status == "stale"
    assert "edited elsewhere" in (vault / "Lists/Groceries.md").read_text()


async def test_elicitation_approves_a_delete_inline(engine, vault: Path, vaulted):  # noqa: F811
    cid, token = await token_for(engine, "read", "delete", "approve", "sessions")
    prompts: list[str] = []

    async def approve(message, response_type, params, context):
        prompts.append(message)
        return "approve"

    async with serve(vaulted, engine) as url:
        result = await call_tool(
            url,
            token,
            "delete_note",
            {"path": "Lists/Groceries.md", "base_hash": h(GROCERIES)},
            elicitation_handler=approve,
        )
    assert result["ok"] and result["data"]["status"] == "applied", result
    assert not (vault / "Lists/Groceries.md").exists()
    assert "delete_note on Lists/Groceries.md" in prompts[0] and "milk" in prompts[0]
    row = await one(engine, "SELECT * FROM approvals WHERE tool = 'delete_note'")
    assert row.status == "approved" and row.decided_by_client == cid


async def test_resolve_approval_needs_the_approve_scope(engine, vault: Path, vaulted):  # noqa: F811
    _, token = await token_for(engine, "read", "modify", "sessions")
    _, approver = await token_for(engine, "read", "approve", "sessions")
    settings = tweak(vaulted, mcp_approval_wait=0.3)
    async with serve(settings, engine) as url:
        waiting = await call_tool(url, token, "edit_note", EDIT)
        aid = waiting["data"]["approval_id"]
        denied = await call_tool(
            url, token, "resolve_approval", {"approval_id": aid, "decision": "approve"}
        )
        approved = await call_tool(
            url, approver, "resolve_approval", {"approval_id": aid, "decision": "approve"}
        )
    assert denied["error"]["code"] == "forbidden"
    assert approved["ok"] and approved["data"]["result"]["ok"], approved
    assert (vault / "Lists/Groceries.md").read_text() == TABLE
    async with engine.connect() as conn:
        assert (await approvals.get(conn, UUID(aid))).status == "approved"


async def test_tool_calls_are_rate_limited(engine, vault: Path, vaulted):  # noqa: F811
    _, token = await token_for(engine, "read", "sessions")
    settings = tweak(vaulted, rate_tools_per_min=2)
    async with serve(settings, engine) as url:
        results = [await call_tool(url, token, "list_notes", {"limit": 1}) for _ in range(3)]
    assert [r["ok"] for r in results] == [True, True, False]
    assert results[2]["error"]["code"] == "rate_limited" and results[2]["error"]["retryable"]


async def test_sessions_scope_guards_session_tools(engine, vault: Path, vaulted):  # noqa: F811
    _, token = await token_for(engine, "read")
    async with serve(vaulted, engine) as url:
        listed = await call_tool(url, token, "list_sessions")
        asked = await call_tool(url, token, "ask_notes", {"message": "hi"})
    assert listed["error"]["code"] == "forbidden"
    assert asked["error"]["code"] == "forbidden"
    assert not await rows(engine, text("SELECT 1 FROM sessions").text)


async def test_ask_notes_elicits_the_approval_and_finishes(engine, vault: Path, vaulted):  # noqa: F811
    cid, token = await token_for(engine, "read", "modify", "approve", "sessions")
    m = models(
        says("", call("read_note", path="Lists/Groceries.md")),
        says(
            "",
            call("edit_note", path="Lists/Groceries.md", base_hash=h(GROCERIES), new_content=TABLE),
        ),
        says("Done: it's a table now."),
    )
    prompts: list[str] = []

    async def approve(message, response_type, params, context):
        prompts.append(message)
        return "approve"

    async with serve(vaulted, engine, m) as url:
        result = await call_tool(
            url, token, "ask_notes", {"message": "table please"}, elicitation_handler=approve
        )
    assert result["ok"], result
    assert result["data"]["status"] == "completed"
    assert result["data"]["answer"] == "Done: it's a table now."
    assert "+| milk |" in prompts[0]
    assert (vault / "Lists/Groceries.md").read_text() == TABLE
    row = await one(engine, "SELECT * FROM approvals WHERE tool = 'edit_note'")
    assert row.decided_by_client == cid and row.run_id is not None


async def test_token_deltas_reach_other_processes(engine, make_settings):
    """A run streaming in one process (say mcp) shows up live in another (api)."""
    from uuid import uuid4

    from notes_ai.sessions.bus import EventBus

    dsn = make_settings().psycopg_dsn
    mcp_bus, api_bus = EventBus(engine, dsn), EventBus(engine, dsn)
    await mcp_bus.start()
    await api_bus.start()
    try:
        sid = uuid4()
        sub = api_bus.subscribe(sid)
        mine = mcp_bus.subscribe(sid)
        for word in ("Hello", " world"):
            mcp_bus.publish_transient(
                sid, "message.delta", {"run_id": "r", "message_id": "m", "delta": word}
            )
        async with asyncio.timeout(3):
            event = await sub.queue.get()
        assert event["type"] == "message.delta" and event["payload"]["delta"] == "Hello world"
        assert api_bus.partial(sid).text == "Hello world"  # late joiners in api catch up
        await asyncio.sleep(0.3)
        assert mine.queue.qsize() == 2  # its own echo is dropped: only the 2 local deltas
    finally:
        await mcp_bus.stop()
        await api_bus.stop()


async def test_late_remote_deltas_after_the_run_ended_are_dropped(engine, make_settings):
    from uuid import uuid4

    from notes_ai.sessions.bus import EventBus

    bus = EventBus(engine, make_settings().psycopg_dsn)
    sid = uuid4()
    sub = bus.subscribe(sid)
    end = {"id": 7, "type": "run.completed", "payload": {"run_id": "r"}}
    bus._deliver(sid, dict(end))
    late = {"o": "other", "s": str(sid), "type": "message.delta"}
    bus._remote_transient(
        json.dumps({**late, "payload": {"run_id": "r", "message_id": "m", "delta": "x"}})
    )
    assert sub.queue.qsize() == 1 and bus.partial(sid) is None
    bus._deliver(sid, {"id": 8, "type": "run.started", "payload": {"run_id": "r"}})  # resumed
    bus._remote_transient(
        json.dumps({**late, "payload": {"run_id": "r", "message_id": "m", "delta": "y"}})
    )
    assert bus.partial(sid).text == "y"
