"""M3 acceptance on a real Postgres and vault, with a scripted tool-calling model: note from a
conversation, list → table, delete shopping list, stale approvals, undo of every change, audit
requester + approver, and no delete without approval."""

from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import text

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import sha256_bytes
from notes_ai.core.ids import uuid7
from notes_ai.ingest.service import IngestService
from notes_ai.orchestrator.models import Models
from notes_ai.orchestrator.runtime import runtime
from notes_ai.policy.clients import ALL_SCOPES, Client, load_client
from notes_ai.sessions import store
from notes_ai.tools import write
from notes_ai.tools.base import Grant, ToolContext
from notes_ai.vault.fs import TRASH_DIR, VaultFS
from tests.integration.conftest import FakeEmbedder, word_count
from tests.integration.conftest import write as write_file
from tests.integration.test_chat import cycling, searcher
from tests.unit.test_act_graph import ToolChat, call, says

GROCERIES = "# Groceries\n\n- milk\n- eggs\n- bread\n"
TABLE = "# Groceries\n\n| Item |\n|---|\n| milk |\n| eggs |\n| bread |\n"
SHOPPING = "# Shopping list\n\n- apples\n- coffee\n"


def h(content: str) -> str:
    return sha256_bytes(content.encode())


@pytest.fixture
async def vaulted(engine, vault, make_settings):
    write_file(vault, "Lists/Groceries.md", GROCERIES)
    write_file(vault, "Lists/Shopping.md", SHOPPING)
    write_file(vault, "Ideas/Old.md", "# Old idea\nflying castle\n")
    settings = make_settings(chunk_max_tokens=400)
    await IngestService(settings, embedder=FakeEmbedder(), counter=word_count).run_once()
    return settings


def models(*replies) -> Models:
    return Models(
        chat=ToolChat(messages=iter(replies)),
        router=cycling('{"route": "act"}'),
        utility=cycling("q"),
        chat_name="fake:chat",
    )


async def make_client(engine, scopes=ALL_SCOPES, overrides="{}") -> Client:
    async with engine.begin() as conn:
        cid = uuid7()
        await conn.execute(
            text(
                "INSERT INTO clients (id, name, kind, scopes, policy_overrides) "
                "VALUES (:id, 'test', 'web', :scopes, CAST(:o AS jsonb))"
            ),
            {"id": cid, "scopes": list(scopes), "o": overrides},
        )
        return await load_client(conn, cid)


async def new_session(engine, client) -> UUID:
    async with engine.begin() as conn:
        return UUID((await store.create_session(conn, client.id))["id"])


async def ask(rt, sid, client, text_):
    await rt.orchestrator.submit(sid, client, text_)
    await rt.orchestrator.wait_idle(sid)


async def decide(rt, approval_id, decision, client, comment=None):
    approval = await rt.orchestrator.decide(approval_id, decision, client, comment)
    await rt.orchestrator.wait_idle(UUID(approval["session_id"]))
    return approval


async def one(engine, sql, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).one()


async def rows(engine, sql, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).all()


async def pending_approval(engine, sid):
    return await one(
        engine, "SELECT * FROM approvals WHERE session_id = :s AND status = 'pending'", s=sid
    )


async def last_answer(engine, sid):
    async with engine.connect() as conn:
        return (await store.list_messages(conn, sid))[-1]


def undo(engine, settings, client, change_id):
    """What `POST /changes/{id}/undo` does: the owner's click is the approval."""
    vault = VaultFS(settings.vault_root, settings.exclude_globs, settings.max_note_bytes)
    ctx = ToolContext(engine, vault, settings, client)

    async def run():
        proposal = await write.prepare(
            ctx, "undo_change", write.UndoChangeArgs(change_id=change_id)
        )
        return await write.apply(ctx, proposal, Grant(direct=True))

    return run()


async def test_note_from_conversation_is_created_and_undoable(engine, vault: Path, vaulted):
    client = await make_client(engine)
    content = "# Game brainstorm\n\n- a roguelike in a flooded library\n"
    m = models(
        says("", call("create_note", path="Ideas/Game brainstorm.md", content=content)),
        says("Saved as Ideas/Game brainstorm.md."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Create a note from this conversation")

    note = vault / "Ideas/Game brainstorm.md"
    assert note.read_text() == content
    answer = await last_answer(engine, sid)
    assert answer["content"] == "Saved as Ideas/Game brainstorm.md."
    [change] = answer["meta"]["changes"]
    assert change["tool"] == "create_note" and change["path"] == "Ideas/Game brainstorm.md"
    version = await one(
        engine, "SELECT * FROM note_versions WHERE change_id = :c", c=change["change_id"]
    )
    assert version.reason == "create" and version.after_hash == h(content)
    audit = await one(
        engine, "SELECT * FROM audit_log WHERE session_id = :s AND action = 'create_note'", s=sid
    )
    assert audit.outcome == "applied" and audit.actor_client_id == client.id
    assert audit.approval_id is None  # create is autonomous
    # The tool call was recorded; re-indexing was queued without waiting for inotify.
    call_row = await one(engine, "SELECT * FROM tool_calls WHERE tool = 'create_note'")
    assert call_row.result_status == "ok"
    assert await rows(engine, "SELECT 1 FROM ingest_jobs WHERE path = 'Ideas/Game brainstorm.md'")

    run = await one(engine, "SELECT resolved FROM runs WHERE session_id = :s", s=sid)
    assert run.resolved is True
    result = await undo(engine, vaulted, client, UUID(change["change_id"]))
    assert result["trashed"] and not note.exists()
    # An undone change means the run didn't resolve the task (§3.2).
    run = await one(engine, "SELECT resolved FROM runs WHERE session_id = :s", s=sid)
    assert run.resolved is False
    trashed = list((vault / TRASH_DIR).rglob("Game brainstorm.md"))
    assert len(trashed) == 1 and trashed[0].read_text() == content


async def test_list_to_table_needs_approval_and_is_audited(engine, vault: Path, vaulted):
    client = await make_client(engine)
    m = models(
        says("", call("read_note", path="Lists/Groceries.md")),
        says(
            "",
            call("edit_note", path="Lists/Groceries.md", base_hash=h(GROCERIES), new_content=TABLE),
        ),
        says("Converted the list in Lists/Groceries.md into a table."),
        says("Second message answered."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Convert the list in Groceries into a table")

        approval = await pending_approval(engine, sid)
        run = await one(engine, "SELECT * FROM runs WHERE session_id = :s", s=sid)
        assert run.status == "waiting_approval"
        assert (vault / "Lists/Groceries.md").read_text() == GROCERIES  # nothing changed yet
        assert approval.tool == "edit_note" and approval.requested_by_client == client.id
        assert "\n-- milk\n" in approval.preview["diff"] and "+| milk |" in approval.preview["diff"]
        assert approval.preview["expected_hash"] == h(GROCERIES)

        # A message sent meanwhile waits behind the approval.
        await rt.orchestrator.submit(sid, client, "and another thing")
        await rt.orchestrator.wait_idle(sid)
        queued = await rows(
            engine, "SELECT 1 FROM messages WHERE session_id = :s AND status = 'queued'", s=sid
        )
        assert len(queued) == 1

        await decide(rt, approval.id, "approve", client)

    assert (vault / "Lists/Groceries.md").read_text() == TABLE
    async with engine.connect() as conn:
        messages = await store.list_messages(conn, sid)
        events = [e["type"] for e in await store.events_after(conn, sid, 0)]
    assert [m["content"] for m in messages if m["role"] == "assistant"] == [
        "Converted the list in Lists/Groceries.md into a table.",
        "Second message answered.",
    ]
    for kind in (
        "tool.started",
        "tool.completed",
        "approval.requested",
        "run.waiting",
        "approval.resolved",
    ):
        assert kind in events
    run = await one(engine, "SELECT * FROM runs WHERE id = :r", r=run.id)
    assert run.status == "completed"
    audit = await one(
        engine, "SELECT * FROM audit_log WHERE run_id = :r AND action = 'edit_note'", r=run.id
    )
    assert audit.outcome == "applied"
    assert audit.actor_client_id == client.id and audit.approved_by_client_id == client.id
    assert audit.approval_id == approval.id
    assert (audit.before_hash, audit.after_hash) == (h(GROCERIES), h(TABLE))
    decided = await one(
        engine,
        "SELECT * FROM audit_log WHERE session_id = :s AND action = 'approval.decide'",
        s=sid,
    )
    assert decided.outcome == "approved" and decided.approved_by_client_id == client.id

    change = (await last_answer_meta(engine, sid))["changes"][0]
    await undo(engine, vaulted, client, UUID(change["change_id"]))
    assert (vault / "Lists/Groceries.md").read_text() == GROCERIES
    with pytest.raises(NotesAIError) as e:
        await undo(engine, vaulted, client, UUID(change["change_id"]))
    assert e.value.code == ErrorCode.CONFLICT  # already undone


async def last_answer_meta(engine, sid):
    async with engine.connect() as conn:
        messages = await store.list_messages(conn, sid)
    return next(
        m["meta"] for m in messages if m["role"] == "assistant" and m["meta"].get("changes")
    )


async def test_delete_shopping_list_goes_to_trash_and_restores(engine, vault: Path, vaulted):
    client = await make_client(engine)
    m = models(
        says("", call("search_notes", query="shopping list")),
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash=h(SHOPPING))),
        says("Moved Lists/Shopping.md to the trash."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Delete my shopping list")
        approval = await pending_approval(engine, sid)
        assert approval.tool == "delete_note"
        assert approval.preview["path"] == "Lists/Shopping.md"
        assert "coffee" in approval.preview["content"]
        await decide(rt, approval.id, "approve", client)

    assert not (vault / "Lists/Shopping.md").exists()
    trash = await one(engine, "SELECT * FROM trash_items")
    assert trash.original_path == "Lists/Shopping.md" and trash.content_hash == h(SHOPPING)
    assert (vault / trash.trash_path).read_text() == SHOPPING
    change = (await last_answer_meta(engine, sid))["changes"][0]
    await undo(engine, vaulted, client, UUID(change["change_id"]))
    assert (vault / "Lists/Shopping.md").read_text() == SHOPPING
    restored = await one(engine, "SELECT restored_at FROM trash_items WHERE id = :i", i=trash.id)
    assert restored.restored_at is not None


async def test_external_edit_during_pending_approval_makes_it_stale(engine, vault: Path, vaulted):
    client = await make_client(engine)
    m = models(
        says("", call("read_note", path="Lists/Groceries.md")),
        says(
            "",
            call("edit_note", path="Lists/Groceries.md", base_hash=h(GROCERIES), new_content=TABLE),
        ),
        says("The note changed while you were deciding, so I didn't touch it."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Make Groceries a table")
        approval = await pending_approval(engine, sid)
        external = GROCERIES + "- butter (added in Obsidian)\n"
        (vault / "Lists/Groceries.md").write_text(external)
        await decide(rt, approval.id, "approve", client)

    assert (vault / "Lists/Groceries.md").read_text() == external
    assert (
        await one(engine, "SELECT status FROM approvals WHERE id = :i", i=approval.id)
    ).status == "stale"
    audit = await one(
        engine, "SELECT * FROM audit_log WHERE session_id = :s AND action = 'edit_note'", s=sid
    )
    assert audit.outcome == "conflict"
    assert not await rows(engine, "SELECT 1 FROM note_versions")
    answer = await last_answer(engine, sid)
    assert "changed" in answer["content"]


async def test_delete_without_approval_is_impossible(engine, vault: Path, vaulted):
    # Even a client whose overrides try to make deletes autonomous gets an approval.
    relaxed = await make_client(engine, overrides='{"destructive": "auto", "modify": "auto"}')
    m = models(
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash=h(SHOPPING))),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, relaxed)
        await ask(rt, sid, relaxed, "Delete my shopping list")
        approval = await pending_approval(engine, sid)
        assert approval.tool == "delete_note"
    assert (vault / "Lists/Shopping.md").exists()

    # Calling the tool layer directly: no grant, a pending (not approved) approval, or an
    # approval for different arguments are all refused, and audited as denied.
    v = VaultFS(vaulted.vault_root, vaulted.exclude_globs)
    ctx = ToolContext(engine, v, vaulted, relaxed)
    proposal = await write.prepare(
        ctx, "delete_note", write.DeleteNoteArgs(path="Lists/Shopping.md", base_hash=h(SHOPPING))
    )
    for grant in (None, Grant(approval_id=approval.id)):
        with pytest.raises(NotesAIError) as e:
            await write.apply(ctx, proposal, grant)
        assert e.value.code == ErrorCode.FORBIDDEN
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE approvals SET status = 'approved' WHERE id = :i"), {"i": approval.id}
        )
    other = await write.prepare(
        ctx, "delete_note", write.DeleteNoteArgs(path="Lists/Groceries.md", base_hash=h(GROCERIES))
    )
    other.paths = proposal.paths  # same lock, different arguments
    with pytest.raises(NotesAIError) as e:
        await write.apply(ctx, other, Grant(approval_id=approval.id))
    assert e.value.code == ErrorCode.FORBIDDEN
    # A client without the approve scope can't self-grant a direct approval.
    no_approve = await make_client(engine, scopes=("read", "delete", "sessions"))
    ctx2 = ToolContext(engine, v, vaulted, no_approve)
    with pytest.raises(NotesAIError):
        await write.apply(ctx2, proposal, Grant(direct=True))
    assert (vault / "Lists/Shopping.md").exists()
    denied = await rows(
        engine,
        "SELECT 1 FROM audit_log WHERE action = 'delete_note' AND outcome = 'denied' "
        "AND actor_client_id = ANY(:ids)",
        ids=[relaxed.id, no_approve.id],
    )
    assert len(denied) == 4
    # The approval was only marked approved to test the grant check: retire the parked run, or
    # the next runtime would resume it and apply the approved delete.
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE runs SET status = 'cancelled' WHERE session_id = :s"),
                           {"s": sid})  # fmt: skip

    # A client without the delete scope gets `forbidden` from the agent's tool call.
    reader = await make_client(engine, scopes=("read", "sessions"))
    m = models(
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash=h(SHOPPING))),
        says("I'm not allowed to delete notes."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, reader)
        await ask(rt, sid, reader, "Delete my shopping list")
    assert (vault / "Lists/Shopping.md").exists()
    tool_call = await one(
        engine, "SELECT * FROM tool_calls WHERE tool = 'delete_note' AND result_status = 'error'"
    )
    assert tool_call.error_code == "forbidden"


async def test_edit_requires_reading_first(engine, vault: Path, vaulted):
    client = await make_client(engine)
    m = models(
        says(
            "",
            call("edit_note", path="Lists/Groceries.md", base_hash=h(GROCERIES), new_content=TABLE),
        ),
        says("I need to read it first."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Make it a table")
    assert not await rows(engine, "SELECT 1 FROM approvals")
    tool_call = await one(engine, "SELECT * FROM tool_calls WHERE tool = 'edit_note'")
    assert tool_call.error_code == "invalid_args"


async def test_reject_with_comment_reaches_the_model(engine, vault: Path, vaulted):
    client = await make_client(engine)
    chat = ToolChat(messages=iter([
        says("", call("read_note", path="Ideas/Old.md")),
        says("", call("move_note", path="Ideas/Old.md", new_path="Archive/Old.md")),
        says("OK, I left it where it is."),
    ]))  # fmt: skip
    m = Models(chat=chat, router=cycling('{"route": "act"}'), utility=cycling("q"), chat_name="f")
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Archive my old idea")
        approval = await pending_approval(engine, sid)
        assert approval.preview["new_path"] == "Archive/Old.md"
        await decide(rt, approval.id, "reject", client, "keep it in Ideas")
        snapshot = await rt.orchestrator.graph.aget_state({"configurable": {"thread_id": str(sid)}})
    tool_texts = [m.content for m in snapshot.values["messages"] if m.type == "tool"]
    assert "rejected" in tool_texts[-1] and "keep it in Ideas" in tool_texts[-1]
    assert (vault / "Ideas/Old.md").exists() and not (vault / "Archive/Old.md").exists()
    with pytest.raises(NotesAIError):  # decided once only
        await rt.orchestrator.decide(approval.id, "approve", client)


async def test_expired_approval_ends_the_run(engine, vault: Path, vaulted):
    client = await make_client(engine)
    m = models(
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash=h(SHOPPING))),
        says("The approval expired, so nothing was deleted."),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Delete my shopping list")
        approval = await pending_approval(engine, sid)
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE approvals SET expires_at = now() - interval '1 s' WHERE id = :i"),
                {"i": approval.id},
            )
        await rt.orchestrator.sweep()
        await rt.orchestrator.wait_idle(sid)
    assert (
        await one(engine, "SELECT status FROM approvals WHERE id = :i", i=approval.id)
    ).status == "expired"
    assert (vault / "Lists/Shopping.md").exists()
    assert (await last_answer(engine, sid))["content"].startswith("The approval expired")


async def test_pending_approval_survives_a_restart(engine, vault: Path, vaulted):
    client = await make_client(engine)
    first = models(
        says("", call("read_note", path="Lists/Groceries.md")),
        says(
            "",
            call("edit_note", path="Lists/Groceries.md", base_hash=h(GROCERIES), new_content=TABLE),
        ),
    )
    async with runtime(vaulted, engine, models=first, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Make Groceries a table")
        approval = await pending_approval(engine, sid)

    second = models(says("Done: Lists/Groceries.md is now a table."))
    async with runtime(vaulted, engine, models=second, searcher=searcher(engine, vaulted)) as rt:
        await decide(rt, approval.id, "approve", client)
    assert (vault / "Lists/Groceries.md").read_text() == TABLE
    assert (await last_answer(engine, sid))["content"].startswith("Done")


async def test_cancel_while_waiting_rejects_and_unblocks(engine, vault: Path, vaulted):
    client = await make_client(engine)
    m = models(
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash=h(SHOPPING))),
    )
    async with runtime(vaulted, engine, models=m, searcher=searcher(engine, vaulted)) as rt:
        sid = await new_session(engine, client)
        await ask(rt, sid, client, "Delete my shopping list")
        run = await one(engine, "SELECT id FROM runs WHERE session_id = :s", s=sid)
        assert await rt.orchestrator.cancel(run.id)
        assert not await rt.orchestrator.cancel(run.id)
    run = await one(engine, "SELECT status FROM runs WHERE id = :r", r=run.id)
    assert run.status == "cancelled"
    approval = await one(engine, "SELECT status FROM approvals WHERE session_id = :s", s=sid)
    assert approval.status == "rejected"
    assert (vault / "Lists/Shopping.md").exists()
