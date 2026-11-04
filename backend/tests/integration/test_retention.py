"""Retention (M6, §2.6, §3.1): old trash is purged from disk, versions beyond the newest 20 and
older than 30 days go, step records of runs older than 90 days go (runs and evidence stay), old
session events and finished ingest jobs go. One process at a time."""

from uuid import UUID

from sqlalchemy import text

from notes_ai.core.ids import uuid7
from notes_ai.orchestrator.retention import LOCK_KEY, Retention
from notes_ai.sessions import store
from notes_ai.vault.fs import TRASH_DIR, VaultFS


async def scalar(engine, sql, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def test_retention_pass(engine, vault, make_settings):
    settings = make_settings()
    old_trash = f"{TRASH_DIR}/20200101T000000000000Z/Lists/Old.md"
    new_trash = f"{TRASH_DIR}/20990101T000000000000Z/Lists/New.md"
    for rel in (old_trash, new_trash):
        (vault / rel).parent.mkdir(parents=True)
        (vault / rel).write_text("# gone\n")
    async with engine.begin() as conn:
        for rel, age in ((old_trash, 40), (new_trash, 10)):
            await conn.execute(
                text(
                    "INSERT INTO trash_items (id, original_path, trash_path, content_hash, "
                    "created_at) VALUES (:id, :o, :t, 'h', now() - make_interval(days => :age))"
                ),
                {"id": uuid7(), "o": rel.split("/", 3)[-1], "t": rel, "age": age},
            )
        for path, age in (("A.md", 40), ("B.md", 5)):
            for i in range(25):
                await conn.execute(
                    text(
                        "INSERT INTO note_versions (change_id, note_path, content, content_hash, "
                        "reason, created_at) VALUES (:id, :p, 'x', 'h', 'edit', "
                        "now() - make_interval(days => :age, mins => :i))"
                    ),
                    {"id": uuid7(), "p": path, "age": age, "i": i},
                )
        sid = UUID((await store.create_session(conn, None))["id"])
        runs = {}
        for name, age in (("old", 100), ("new", 1)):
            runs[name] = uuid7()
            await conn.execute(
                text(
                    "INSERT INTO runs (id, session_id, status, started_at, ended_at) VALUES "
                    "(:id, :s, 'completed', now() - make_interval(days => :age), "
                    "now() - make_interval(days => :age))"
                ),
                {"id": runs[name], "s": sid, "age": age},
            )
            await conn.execute(
                text(
                    "INSERT INTO steps (id, run_id, seq, kind, name, status) "
                    "VALUES (:id, :r, 1, 'llm', 'respond', 'ok')"
                ),
                {"id": uuid7(), "r": runs[name]},
            )
        await conn.execute(
            text(
                "UPDATE session_events SET created_at = now() - interval '40 days' "
                "WHERE session_id = :s"
            ),
            {"s": sid},
        )
        await store.append_event(conn, sid, "session.updated", {})
        await conn.execute(
            text(
                "INSERT INTO ingest_jobs (path, reason, status, created_at) VALUES "
                "('a.md', 'event', 'done', now() - interval '8 days'), "
                "('b.md', 'event', 'done', now())"
            )
        )

    retention = Retention(engine, VaultFS(vault, []), settings)
    started = await scalar(engine, "SELECT clock_timestamp()")  # audit_log is never truncated
    counts = await retention.run_once()

    assert counts["trash"] == 1
    assert not (vault / old_trash).exists() and (vault / new_trash).exists()
    assert not (vault / TRASH_DIR / "20200101T000000000000Z").exists()  # empty dirs removed
    assert await scalar(engine, "SELECT count(*) FROM trash_items WHERE purged_at IS NOT NULL") == 1
    purge = await scalar(
        engine, "SELECT count(*) FROM audit_log WHERE action = 'trash.purge' AND at >= :t",
        t=started,
    )  # fmt: skip
    assert purge == 1
    assert counts["versions"] == 5
    assert await scalar(engine, "SELECT count(*) FROM note_versions WHERE note_path = 'A.md'") == 20
    assert await scalar(engine, "SELECT count(*) FROM note_versions WHERE note_path = 'B.md'") == 25
    assert await scalar(engine, "SELECT count(*) FROM steps WHERE run_id = :r", r=runs["old"]) == 0
    assert await scalar(engine, "SELECT count(*) FROM steps WHERE run_id = :r", r=runs["new"]) == 1
    assert await scalar(engine, "SELECT count(*) FROM runs") == 2  # runs (and evidence) stay
    assert await scalar(engine, "SELECT count(*) FROM session_events WHERE session_id = :s",
                        s=sid) == 1  # fmt: skip
    assert await scalar(engine, "SELECT count(*) FROM ingest_jobs") == 1

    # A second pass has nothing left to do.
    again = await retention.run_once()
    assert not any(again.values())


async def test_one_retention_pass_at_a_time(engine, vault, make_settings):
    retention = Retention(engine, VaultFS(vault, []), make_settings())
    async with engine.connect() as other:
        await other.execute(
            text("SELECT pg_advisory_lock(hashtextextended(:k, 0))"), {"k": LOCK_KEY}
        )
        assert await retention.run_once() is None
        await other.execute(
            text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), {"k": LOCK_KEY}
        )
        await other.commit()
    assert await retention.run_once() is not None
