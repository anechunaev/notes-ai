"""Shutdown and resume (M6, §4.1): a run stopped by `close()` is `interrupted` and the next
runtime resumes it from its checkpoint; an orphaned `running` run (dead process) is resumed too,
once; a resumed run doesn't apply a write twice; a decided approval left behind by a crash is
picked up by the sweep."""

import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import text

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.orchestrator.runtime import runtime
from notes_ai.sessions import store
from notes_ai.tools import write
from notes_ai.tools.base import ToolContext
from notes_ai.tools.runner import RunContext
from notes_ai.vault.fs import VaultFS
from tests.integration.test_chat import SlowChat, indexed, make_client, models, searcher  # noqa: F401
from tests.integration.test_writes import h, one, rows, vaulted  # noqa: F401
from tests.integration.test_writes import make_client as make_write_client
from tests.integration.test_writes import models as act_models
from tests.integration.test_writes import new_session as new_write_session
from tests.unit.test_act_graph import call, says

ANSWER = "You planned a roguelike [1]."


async def wait_for(predicate, seconds=10.0):
    deadline = asyncio.get_running_loop().time() + seconds
    while not await predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.02)


async def run_row(engine, sid):
    async with engine.connect() as conn:
        return (
            await conn.execute(text("SELECT * FROM runs WHERE session_id = :s"), {"s": sid})
        ).one()


async def test_shutdown_interrupts_and_next_runtime_resumes(engine, indexed):  # noqa: F811
    client = await make_client(engine)
    slow = SlowChat(messages=iter([AIMessage(ANSWER)]))
    settings = indexed.with_overrides(shutdown_grace=10)
    async with runtime(
        settings, engine, models=models(slow), searcher=searcher(engine, settings)
    ) as rt:
        async with engine.begin() as conn:
            sid = UUID((await store.create_session(conn, client.id))["id"])
        sub = rt.bus.subscribe(sid)
        await rt.orchestrator.submit(sid, client, "Do I have notes about video game ideas?")
        # Shut down while the answer streams: respond finishes, cite_check doesn't start.
        while (await sub.queue.get())["type"] != "message.delta":
            pass
        await rt.orchestrator.close()
        run = await run_row(engine, sid)
        assert run.status == "interrupted" and run.resumes == 0
        async with engine.connect() as conn:
            assert [m["role"] for m in await store.list_messages(conn, sid)] == ["user"]
            types = [e["type"] for e in await store.events_after(conn, sid, 0)]
        assert types[-1] == "run.interrupted"

    # The next process resumes it from the checkpoint: only cite_check is left to run.
    async with runtime(indexed, engine, models=models(), searcher=searcher(engine, indexed)) as rt:
        await rt.orchestrator.wait_idle(sid)
    run = await run_row(engine, sid)
    assert (run.status, run.resumes) == ("completed", 1)
    async with engine.connect() as conn:
        messages = await store.list_messages(conn, sid)
        steps = await rows_(conn, run.id)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[-1]["content"] == ANSWER
    assert [s.name for s in steps].count("respond") == 1  # respond wasn't run again
    assert steps[-1].name == "cite_check"


async def test_orphaned_run_without_checkpoint_restarts_once(engine, indexed):  # noqa: F811
    client = await make_client(engine)
    async with engine.begin() as conn:
        sid = UUID((await store.create_session(conn, client.id))["id"])
        msg = await store.add_message(conn, sid, "user", "Do I have notes about game ideas?",
                                      client_id=client.id)  # fmt: skip
        run_id = uuid7()
        # Its process died before the graph's first checkpoint (heartbeat recent: at startup
        # any `running` run is checked, and the free session lock proves it is an orphan).
        await conn.execute(
            text(
                "INSERT INTO runs (id, session_id, client_id, trigger_message_id, status, "
                "heartbeat_at) VALUES (:id, :s, :c, :m, 'running', now())"
            ),
            {"id": run_id, "s": sid, "c": client.id, "m": UUID(msg["id"])},
        )
    async with runtime(indexed, engine, models=models(), searcher=searcher(engine, indexed)) as rt:
        await wait_for(lambda: _status_is(engine, run_id, "completed"))
        await rt.orchestrator.wait_idle(sid)
    run = await run_row(engine, sid)
    assert (run.status, run.resumes) == ("completed", 1)
    async with engine.connect() as conn:
        messages = await store.list_messages(conn, sid)
    assert messages[-1]["role"] == "assistant" and "roguelike" in messages[-1]["content"]


async def test_resumed_run_does_not_apply_a_write_twice(engine, vault: Path, vaulted):  # noqa: F811
    client = await make_write_client(engine)
    sid = await new_write_session(engine, client)
    run_id = uuid7()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, session_id, client_id, status) "
                "VALUES (:id, :s, :c, 'completed')"
            ),  # fmt: skip
            {"id": run_id, "s": sid, "c": client.id},
        )
    content = "# Idea\n\nflying castle\n"
    async with runtime(
        vaulted, engine, models=act_models(), searcher=searcher(engine, vaulted)
    ) as rt:
        rc = RunContext(client, sid, run_id)
        first = await rt.tools.execute(
            rc, "create_note", {"path": "Ideas/New.md", "content": content}
        )
        # The same call again, as a resumed run re-running its tools node would make it.
        again = await rt.tools.execute(
            rc, "create_note", {"path": "Ideas/New.md", "content": content}
        )
    assert first.result["ok"] and again.result["ok"]
    assert again.result["data"]["deduped"] is True
    assert again.change["change_id"] == first.change["change_id"]
    versions = await rows(engine, "SELECT 1 FROM note_versions WHERE run_id = :r", r=run_id)
    assert len(versions) == 1
    outcomes = await rows(
        engine, "SELECT outcome FROM audit_log WHERE run_id = :r ORDER BY id", r=run_id
    )
    assert [o.outcome for o in outcomes] == ["applied"]  # the replay wrote nothing
    decisions = await rows(
        engine, "SELECT decision FROM steps WHERE run_id = :r ORDER BY seq", r=run_id
    )
    assert decisions[-1].decision == {"deduped": True}

    # Without a run (an MCP caller) nothing is replayed: the same create is `exists`.
    v = VaultFS(vaulted.vault_root, vaulted.exclude_globs)
    ctx = ToolContext(engine, v, vaulted, client)
    args = write.CreateNoteArgs(path="Ideas/New.md", content=content)
    with pytest.raises(NotesAIError) as e:
        await write.prepare(ctx, "create_note", args)
    assert e.value.code == ErrorCode.EXISTS


async def test_sweep_resumes_a_run_whose_decided_approval_was_stranded(engine, vaulted):  # noqa: F811
    client = await make_write_client(engine)
    m = act_models(
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash=h(SHOPPING_))),
        says("Deleted."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_write_session(engine, client)
        await rt.orchestrator.submit(sid, client, "Delete my shopping list")
        await rt.orchestrator.wait_idle(sid)
        approval = await one(engine, "SELECT * FROM approvals WHERE session_id = :s", s=sid)
        # Decided in the database, but the process died before it resumed the run.
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE approvals SET status = 'approved', decided_at = now() WHERE id = :i"),
                {"i": approval.id},
            )
        await rt.orchestrator.sweep()
        await wait_for(lambda: _status_is_session(engine, sid, "completed"))
        await rt.orchestrator.wait_idle(sid)
    assert not (vaulted.vault_root / "Lists/Shopping.md").exists()


SHOPPING_ = "# Shopping list\n\n- apples\n- coffee\n"


async def rows_(conn, run_id):
    return (
        await conn.execute(
            text("SELECT name FROM steps WHERE run_id = :r ORDER BY seq"), {"r": run_id}
        )
    ).all()


async def _status_is(engine, run_id, status) -> bool:
    async with engine.connect() as conn:
        value = (
            await conn.execute(text("SELECT status FROM runs WHERE id = :id"), {"id": run_id})
        ).scalar_one()
    return value == status


async def _status_is_session(engine, sid, status) -> bool:
    async with engine.connect() as conn:
        value = (
            await conn.execute(
                text("SELECT status FROM runs WHERE session_id = :s ORDER BY started_at DESC"),
                {"s": sid},
            )
        ).first()
    return value is not None and value.status == status
