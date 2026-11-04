"""The chat runtime on a real Postgres with fake models: events, citations, evidence, restart,
scope, queueing, cancellation and stale-run recovery."""

import asyncio
import itertools
from uuid import UUID

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from sqlalchemy import text

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.ingest.service import IngestService
from notes_ai.orchestrator.models import Models
from notes_ai.orchestrator.runtime import runtime
from notes_ai.policy.clients import ALL_SCOPES, Client, load_client
from notes_ai.rag.search import Searcher
from notes_ai.sessions import store
from tests.integration.conftest import FakeEmbedder, word_count, write

ROUTE = '{"route": "retrieve"}'


def cycling(*replies: str) -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=(AIMessage(r) for r in itertools.cycle(replies)))


class SlowChat(GenericFakeChatModel):
    """Streams slowly so a run can be observed (or cancelled) while it's active."""

    async def _astream(self, *args, **kwargs):
        async for chunk in super()._astream(*args, **kwargs):
            await asyncio.sleep(0.05)
            yield chunk


def models(chat=None) -> Models:
    return Models(
        chat=chat or cycling("You planned a roguelike [1] and something invented [9]."),
        router=cycling(ROUTE),
        utility=cycling("game ideas follow-up"),
        chat_name="fake:chat",
    )


@pytest.fixture
async def indexed(engine, vault, make_settings):
    write(vault, "Projects/Game Ideas.md", "# Game Ideas\n\n## Roguelike\nflooded library game\n")
    write(vault, "Private/secret games.md", "# Secret\ngame ideas nobody may see game game\n")
    write(vault, "Lists/Shopping.md", "# Shopping\nmilk eggs bread\n")
    settings = make_settings(chunk_max_tokens=400)
    await IngestService(settings, embedder=FakeEmbedder(), counter=word_count).run_once()
    return settings


def searcher(engine, settings) -> Searcher:
    return Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None)


async def new_session(engine, client_id=None) -> UUID:
    async with engine.begin() as conn:
        return UUID((await store.create_session(conn, client_id))["id"])


async def make_client(engine, deny=()) -> Client:
    async with engine.begin() as conn:
        cid = uuid7()
        await conn.execute(
            text(
                "INSERT INTO clients (id, name, kind, scopes, path_allow, path_deny) "
                "VALUES (:id, 'test', 'web', :scopes, '{**}', :deny)"
            ),
            {"id": cid, "scopes": list(ALL_SCOPES), "deny": list(deny)},
        )
        return await load_client(conn, cid)


async def ask(rt, session_id, client, question):
    await rt.orchestrator.submit(session_id, client, question)
    await rt.orchestrator.wait_idle(session_id)


async def test_turn_persists_events_citations_evidence_and_steps(engine, indexed):
    client = await make_client(engine)
    async with runtime(indexed, engine, models=models(), searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        sub = rt.bus.subscribe(sid)
        await ask(rt, sid, client, "Do I have notes about video game ideas?")

    async with engine.connect() as conn:
        events = await store.events_after(conn, sid, 0)
        messages = await store.list_messages(conn, sid)
        runs_sql = text("SELECT * FROM runs WHERE session_id = :s")
        run = (await conn.execute(runs_sql, {"s": sid})).one()
        evidence = (
            await conn.execute(
                text(
                    "SELECT note_path, cited, rank FROM run_evidence "
                    "WHERE run_id = :r ORDER BY rank"
                ),
                {"r": run.id},
            )
        ).all()
        steps = (
            await conn.execute(
                text("SELECT kind, name, status FROM steps WHERE run_id = :r ORDER BY seq"),
                {"r": run.id},
            )
        ).all()

    types = [e["type"] for e in events]
    assert types == [
        "session.created",
        "message.created",
        "run.started",
        "run.step",
        "run.step",
        "run.step",
        "run.step",
        "message.completed",
        "run.completed",
    ]
    assert [e["payload"]["node"] for e in events if e["type"] == "run.step"] == [
        "route",
        "retrieve",
        "respond",
        "cite_check",
    ]

    user, answer = messages
    assert user["role"] == "user" and user["status"] == "done" and user["run_id"] == str(run.id)
    assert answer["content"] == "You planned a roguelike [1] and something invented."
    assert answer["meta"]["citation_repaired"] is True
    [cite] = answer["citations"]
    assert cite["n"] == 1 and cite["path"] == evidence[0].note_path
    assert cite["line_start"] >= 1 and cite["line_end"] >= cite["line_start"]
    assert evidence[0].cited and not any(e.cited for e in evidence[1:])

    assert run.status == "completed" and run.route == "retrieve"
    assert run.prompt_version.startswith("v1-") and run.model == "fake:chat"
    assert run.ttft_ms is not None and run.latency_ms >= run.ttft_ms
    assert [(s.kind, s.name) for s in steps] == [
        ("llm", "route"),
        ("retrieve", "search_notes"),
        ("rerank", "rerank"),
        ("llm", "respond"),
        ("cite_check", "cite_check"),
    ]

    # Live subscribers got the transient deltas, then the persisted completion.
    received = []
    while not sub.queue.empty():
        received.append(sub.queue.get_nowait())
    deltas = "".join(e["payload"]["delta"] for e in received if e["type"] == "message.delta")
    assert deltas == "You planned a roguelike [1] and something invented [9]."
    assert received[-1]["type"] == "run.completed"
    # Deltas are never persisted.
    assert "message.delta" not in types


async def test_history_survives_a_restart(engine, indexed):
    client = await make_client(engine)
    async with runtime(indexed, engine, models=models(), searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        await ask(rt, sid, client, "game ideas?")

    # A fresh runtime: new checkpointer pool, new graph, new bus (as after a container restart).
    utility = cycling("roguelike setting")
    m = models(chat=cycling("It's in a flooded library [1]."))
    m = Models(chat=m.chat, router=m.router, utility=utility, chat_name=m.chat_name)
    async with runtime(indexed, engine, models=m, searcher=searcher(engine, indexed)) as rt:
        await ask(rt, sid, client, "where is it set?")
        config = {"configurable": {"thread_id": str(sid)}}
        state = (await rt.orchestrator.graph.aget_state(config)).values

    assert [msg.content for msg in state["messages"]] == [
        "game ideas?",
        "You planned a roguelike [1] and something invented.",
        "where is it set?",
        "It's in a flooded library [1].",
    ]
    assert state["query"] == "roguelike setting"  # the follow-up was rewritten with history
    async with engine.connect() as conn:
        assert len(await store.list_messages(conn, sid)) == 4


async def test_scope_keeps_out_of_scope_notes_out_of_evidence(engine, indexed):
    client = await make_client(engine, deny=["Private/**"])
    async with runtime(indexed, engine, models=models(), searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        await ask(rt, sid, client, "secret game ideas nobody may see")
    async with engine.connect() as conn:
        paths = (await conn.execute(text("SELECT note_path FROM run_evidence"))).scalars().all()
    assert paths and not any(p.startswith("Private/") for p in paths)


async def test_messages_queue_and_run_one_at_a_time(engine, indexed):
    client = await make_client(engine)
    slow = models(chat=SlowChat(messages=(AIMessage(r) for r in itertools.cycle(["one two [1]"]))))
    async with runtime(indexed, engine, models=slow, searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        await rt.orchestrator.submit(sid, client, "first")
        await rt.orchestrator.submit(sid, client, "second")
        await asyncio.sleep(0.1)
        async with engine.connect() as conn:
            queued = (
                (
                    await conn.execute(
                        text(
                            "SELECT content FROM messages "
                            "WHERE status = 'queued' AND session_id = :s"
                        ),
                        {"s": sid},
                    )
                )
                .scalars()
                .all()
            )
        assert queued == ["second"]
        await rt.orchestrator.wait_idle(sid)

    async with engine.connect() as conn:
        runs = (
            await conn.execute(
                text(
                    "SELECT m.content, r.started_at, r.ended_at, r.status FROM runs r "
                    "JOIN messages m ON m.id = r.trigger_message_id ORDER BY r.started_at"
                )
            )
        ).all()
    assert [r.content for r in runs] == ["first", "second"]
    assert all(r.status == "completed" for r in runs)
    assert runs[0].ended_at <= runs[1].started_at


async def test_cancel_ends_the_run_with_a_message(engine, indexed):
    client = await make_client(engine)
    long = "word " * 200
    slow = models(chat=SlowChat(messages=(AIMessage(r) for r in itertools.cycle([long]))))
    async with runtime(indexed, engine, models=slow, searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        await rt.orchestrator.submit(sid, client, "tell me everything")
        for _ in range(100):
            if rt.bus.partial(sid) is not None:
                break
            await asyncio.sleep(0.02)
        run_id = UUID(rt.bus.partial(sid).run_id)
        assert await rt.orchestrator.cancel(run_id)
        await rt.orchestrator.wait_idle(sid)

    async with engine.connect() as conn:
        status = (
            await conn.execute(text("SELECT status FROM runs WHERE id = :id"), {"id": run_id})
        ).scalar_one()
        messages = await store.list_messages(conn, sid)
        events = [e["type"] for e in await store.events_after(conn, sid, 0)]
    assert status == "cancelled"
    assert messages[-1]["status"] == "failed" and "Cancelled" in messages[-1]["content"]
    assert events[-1] == "run.cancelled"


async def test_sweep_fails_stale_runs_already_resumed(engine, indexed):
    # A stale run is resumed once (test_resume.py); one that was resumed already fails.
    async with engine.begin() as conn:
        sid = UUID((await store.create_session(conn, None))["id"])
        run_id = uuid7()
        await conn.execute(
            text(
                "INSERT INTO runs (id, session_id, status, started_at, heartbeat_at, resumes) "
                "VALUES (:id, :s, 'running', now() - interval '5 min', now() - interval '5 min', 1)"
            ),
            {"id": run_id, "s": sid},
        )
    async with runtime(
        indexed, engine, models=models(), searcher=searcher(engine, indexed)
    ) as rt:  # start() sweeps and kicks the session
        await rt.orchestrator.wait_idle(sid)
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, error_code FROM runs WHERE id = :id"), {"id": run_id}
            )
        ).one()
        messages = await store.list_messages(conn, sid)
    assert (row.status, row.error_code) == ("failed", "interrupted")
    assert "interrupted by a restart" in messages[-1]["content"]


async def test_delete_session_removes_rows_and_checkpoint(engine, indexed):
    client = await make_client(engine)
    async with runtime(indexed, engine, models=models(), searcher=searcher(engine, indexed)) as rt:
        sid = await new_session(engine, client.id)
        await ask(rt, sid, client, "Do I have notes about video game ideas?")

        # Another holder of the session lock (a draining process) blocks deletion.
        async with engine.connect() as other:
            await other.execute(
                text("SELECT pg_advisory_lock(hashtextextended(:k, 0))"), {"k": f"session:{sid}"}
            )
            with pytest.raises(NotesAIError) as exc:
                await rt.orchestrator.delete_session(sid, client)
            assert exc.value.code is ErrorCode.CONFLICT
            await other.execute(
                text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), {"k": f"session:{sid}"}
            )
            await other.commit()

        # So does a run that is still active (e.g. waiting for an approval).
        run_id = uuid7()
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO runs (id, session_id, status, heartbeat_at) "
                    "VALUES (:id, :s, 'waiting_approval', now())"
                ),
                {"id": run_id, "s": sid},
            )
        with pytest.raises(NotesAIError) as exc:
            await rt.orchestrator.delete_session(sid, client)
        assert exc.value.code is ErrorCode.CONFLICT
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM runs WHERE id = :id"), {"id": run_id})

        async with engine.connect() as conn:
            checkpoints = text("SELECT count(*) FROM checkpoints WHERE thread_id = :t")
            assert (await conn.execute(checkpoints, {"t": str(sid)})).scalar_one() > 0

        sub = rt.bus.subscribe(sid)
        assert await rt.orchestrator.delete_session(sid, client) is True
        assert sub.queue.get_nowait()["type"] == "session.deleted"
        assert await rt.orchestrator.delete_session(sid, client) is False

    async with engine.connect() as conn:
        left = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM messages WHERE session_id = :s) "
                    "     + (SELECT count(*) FROM runs WHERE session_id = :s) "
                    "     + (SELECT count(*) FROM session_events WHERE session_id = :s) "
                    "     + (SELECT count(*) FROM checkpoints WHERE thread_id = CAST(:s AS text))"
                ),
                {"s": sid},
            )
        ).scalar_one()
        audit = (
            await conn.execute(
                text(
                    "SELECT actor_client_id, outcome FROM audit_log "
                    "WHERE session_id = :s AND action = 'session.delete'"
                ),
                {"s": sid},
            )
        ).one()
    assert left == 0
    assert (audit.actor_client_id, audit.outcome) == (client.id, "applied")
