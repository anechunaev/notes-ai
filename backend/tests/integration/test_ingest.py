"""Ingestion against a real Postgres: indexing, incremental re-embed, moves, deletes, guards."""

import asyncio
import time

from sqlalchemy import text

from notes_ai.health import check_ingest_lag
from notes_ai.ingest import state
from notes_ai.ingest.service import IngestService
from tests.integration.conftest import FakeEmbedder, word_count, write

GAMES = """---
tags: [ideas]
---
# Game ideas

## Puzzle
A puzzle game about mirrors and light. See [[Shopping]].

## Roguelike
A roguelike set in a flooded library. #games
"""


def service(settings, embedder=None, **kw) -> IngestService:
    return IngestService(settings, embedder=embedder or FakeEmbedder(), counter=word_count, **kw)


async def notes(engine) -> dict[str, dict]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id, path, title, deleted_at FROM notes ORDER BY path")
        )
        return {r.path: dict(r._mapping) for r in rows}


async def chunk_ids(engine, note_id) -> list:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id FROM chunks WHERE note_id = :id ORDER BY ord"), {"id": note_id}
        )
        return [r.id for r in rows]


async def test_index_vault(engine, vault, make_settings):
    write(vault, "Games.md", GAMES)
    write(vault, "Shopping.md", "# Shopping\n- milk\n- eggs\n")
    write(vault, ".obsidian/workspace.md", "# not a note")
    write(vault, "image.png", "binary")
    svc = service(make_settings())
    await svc.run_once()

    indexed = await notes(engine)
    assert set(indexed) == {"Games.md", "Shopping.md"}
    assert indexed["Games.md"]["title"] == "Game ideas"
    async with engine.connect() as conn:
        chunks = (
            await conn.execute(
                text(
                    "SELECT heading_path, line_start, line_end, embedding IS NOT NULL AS emb "
                    "FROM chunks c JOIN notes n ON n.id = c.note_id "
                    "WHERE n.path = 'Games.md' ORDER BY ord"
                )
            )
        ).all()
        tags = set((await conn.execute(text("SELECT tag FROM note_tags"))).scalars())
        link = (await conn.execute(text("SELECT dst_path, dst_note_id FROM note_links"))).one()
    assert all(c.emb for c in chunks)
    assert chunks[0].heading_path == ["Game ideas", "Puzzle"] and chunks[0].line_start == 4
    assert tags == {"ideas", "games"}
    assert link.dst_path == "Shopping" and link.dst_note_id == indexed["Shopping.md"]["id"]


async def test_reindex_embeds_only_changed_chunks(engine, vault, make_settings):
    path = write(vault, "Games.md", GAMES)
    emb = FakeEmbedder()
    await service(make_settings(), emb).run_once()
    note_id = (await notes(engine))["Games.md"]["id"]
    before = await chunk_ids(engine, note_id)
    first = emb.texts

    await service(make_settings(), emb).run_once()  # nothing changed
    assert emb.texts == first

    path.write_text(GAMES.replace("flooded library", "sunken cathedral"))
    await service(make_settings(), emb).run_once()
    after = await chunk_ids(engine, note_id)
    assert emb.texts == first + 1  # only the Roguelike chunk was re-embedded
    assert after[0] == before[0] and after[1] != before[1]


async def test_rename_keeps_note_id_via_reconcile(engine, vault, make_settings):
    write(vault, "Games.md", GAMES)
    emb = FakeEmbedder()
    await service(make_settings(), emb).run_once()
    note_id = (await notes(engine))["Games.md"]["id"]
    chunks = await chunk_ids(engine, note_id)
    embedded = emb.texts

    # Same folder: the chunk prefix is unchanged, so chunks keep their ids and embeddings.
    (vault / "Games.md").rename(vault / "Game Ideas.md")
    await service(make_settings(), emb).run_once()
    indexed = await notes(engine)
    assert set(indexed) == {"Game Ideas.md"}
    assert indexed["Game Ideas.md"]["id"] == note_id
    assert await chunk_ids(engine, note_id) == chunks
    assert emb.texts == embedded

    # Another folder: still the same note, but the folder is in the prefix, so re-embedded.
    (vault / "Projects").mkdir()
    (vault / "Game Ideas.md").rename(vault / "Projects" / "Game Ideas.md")
    await service(make_settings(), emb).run_once()
    indexed = await notes(engine)
    assert set(indexed) == {"Projects/Game Ideas.md"}
    assert indexed["Projects/Game Ideas.md"]["id"] == note_id
    assert len(await chunk_ids(engine, note_id)) == len(chunks)
    assert emb.texts == embedded + len(chunks)


async def test_rename_keeps_note_id_via_watcher_events(engine, vault, make_settings):
    write(vault, "Games.md", GAMES)
    svc = service(make_settings())
    await svc.run_once()
    note_id = (await notes(engine))["Games.md"]["id"]

    (vault / "Games.md").rename(vault / "Renamed.md")
    # Watcher order for a rename: the source path settles first, then the destination.
    await svc.on_settled("Games.md")
    await svc.on_settled("Renamed.md")
    await svc.drain()

    indexed = await notes(engine)
    assert set(indexed) == {"Renamed.md"}
    assert indexed["Renamed.md"]["id"] == note_id


async def test_delete_soft_deletes_and_drops_chunks(engine, vault, make_settings):
    write(vault, "Games.md", GAMES)
    path = write(vault, "Shopping.md", "# Shopping\n- milk\n")
    await service(make_settings()).run_once()
    path.unlink()
    await service(make_settings()).run_once()

    indexed = await notes(engine)
    assert indexed["Shopping.md"]["deleted_at"] is not None
    assert await chunk_ids(engine, indexed["Shopping.md"]["id"]) == []
    async with engine.connect() as conn:
        link = (await conn.execute(text("SELECT dst_note_id FROM note_links"))).scalar_one()
    assert link is None  # the [[Shopping]] link no longer resolves


async def test_mass_delete_is_held(engine, vault, make_settings):
    for i in range(10):
        write(vault, f"n{i}.md", f"# Note {i}\nbody {i}\n")
    await service(make_settings()).run_once()
    for i in range(5):
        (vault / f"n{i}.md").unlink()

    await service(make_settings()).run_once()
    indexed = await notes(engine)
    assert all(n["deleted_at"] is None for n in indexed.values())
    health = await check_ingest_lag()
    assert health.status == "degraded" and "vault_guard" in health.detail

    await service(make_settings(), allow_mass_delete=True).run_once()
    indexed = await notes(engine)
    assert sum(n["deleted_at"] is not None for n in indexed.values()) == 5
    async with engine.connect() as conn:
        assert await state.get_states(conn, state.VAULT_GUARD) == {}


async def test_watcher_deletes_trip_rolling_guard(engine, vault, make_settings):
    for i in range(10):
        write(vault, f"n{i}.md", f"# Note {i}\n")
    svc = service(make_settings(mass_delete_min=3))
    await svc.run_once()
    for i in range(4):
        (vault / f"n{i}.md").unlink()
        await svc.on_settled(f"n{i}.md")
    await svc.drain()
    deleted = sum(n["deleted_at"] is not None for n in (await notes(engine)).values())
    assert deleted == 2  # the third delete crosses 20% and is held
    async with engine.connect() as conn:
        assert state.VAULT_GUARD in await state.get_states(conn, state.VAULT_GUARD)


async def test_unmounted_vault_never_purges(engine, vault, make_settings):
    write(vault, "a.md", "# A\n")
    await service(make_settings()).run_once()
    await service(make_settings(vault_root=vault.parent / "missing")).run_once()
    assert (await notes(engine))["a.md"]["deleted_at"] is None


async def test_excluded_paths_are_never_indexed(engine, vault, make_settings):
    write(vault, "Private/diary.md", "# Diary\nsecret\n")
    write(vault, "Public.md", "# Public\n")
    await service(make_settings(exclude_globs=["Private/**"])).run_once()
    assert set(await notes(engine)) == {"Public.md"}

    # Excluding an already-indexed folder purges it, without tripping the mass-delete guard.
    await service(make_settings()).run_once()
    assert "Private/diary.md" in await notes(engine)
    await service(make_settings(exclude_globs=["Private"])).run_once()
    assert (await notes(engine))["Private/diary.md"]["deleted_at"] is not None


async def test_edit_is_indexed_within_3s(engine, vault, make_settings):
    path = write(vault, "Live.md", "# Live\nfirst version\n")
    svc = service(make_settings(ingest_debounce=1.0))
    stop = asyncio.Event()
    runner = asyncio.create_task(svc.run(stop))
    try:
        await _wait_for(engine, "first version", within=10)
        await asyncio.sleep(0.5)  # watcher is up once the startup reconcile has run
        started = time.monotonic()
        path.write_text("# Live\nsecond version\n")
        await _wait_for(engine, "second version", within=3)
        assert time.monotonic() - started <= 3
    finally:
        stop.set()
        await runner


async def _wait_for(engine, needle: str, within: float) -> None:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        async with engine.connect() as conn:
            hit = (
                await conn.execute(
                    text("SELECT count(*) FROM chunks WHERE text LIKE :n"), {"n": f"%{needle}%"}
                )
            ).scalar_one()
        if hit:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{needle!r} not indexed within {within}s")
