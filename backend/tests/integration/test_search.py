"""Hybrid search on a real Postgres: scope filtering in both branches, filters, degraded modes."""

import re

import pytest
from sqlalchemy import text

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.ingest.service import IngestService
from notes_ai.policy.scope import Scope, glob_to_regex
from notes_ai.rag.search import Searcher, SearchFilters, build_where
from tests.integration.conftest import FakeEmbedder, bow_vector, word_count, write

PRIVATE = Scope(("**",), ("Private/**",))


class FailingReranker:
    async def rerank(self, query, texts):
        raise NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, "down")


class ReverseReranker:
    """Scores the last candidate highest, to prove the rerank order is applied."""

    async def rerank(self, query, texts):
        return [float(i) for i in range(len(texts))]


class FailingEmbedder(FakeEmbedder):
    async def embed(self, texts):
        raise NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, "down")


@pytest.fixture
async def indexed(engine, vault, make_settings):
    write(vault, "Private/zanzibar.md", "# Zanzibar plans\nzanzibar zanzibar spice trip\n")
    write(vault, "Private/Sub/deep.md", "# Deep\nzanzibar hidden deeper\n")
    write(vault, "Travel/trip.md", "---\ntags: [travel]\n---\n# Trip\nspice market visit\n")
    write(vault, "Games/ideas.md", "# Game ideas\nroguelike in a flooded library\n")
    for i in range(12):
        write(vault, f"Bulk/note{i}.md", f"# Bulk {i}\nspice note number {i}\n")
    settings = make_settings()
    await IngestService(settings, embedder=FakeEmbedder(), counter=word_count).run_once()
    return settings


def searcher(engine, settings, embedder=None, reranker=None) -> Searcher:
    return Searcher(engine, settings, embedder=embedder or FakeEmbedder(), reranker=reranker)


async def test_out_of_scope_never_returned_by_any_branch(engine, indexed):
    s = searcher(engine, indexed)
    where, params = build_where(PRIVATE, None)
    lexical = await s._lexical("zanzibar", where, params)
    vector = await s._vector(bow_vector("zanzibar zanzibar spice trip"), where, params)
    async with engine.connect() as conn:
        paths = set(
            (
                await conn.execute(
                    text(
                        "SELECT n.path FROM chunks c JOIN notes n ON n.id = c.note_id "
                        "WHERE c.id = ANY(:ids)"
                    ),
                    {"ids": lexical + vector},
                )
            ).scalars()
        )
    assert vector, "the vector branch should still return in-scope rows"
    assert not any(p.startswith("Private/") for p in paths)

    for embedder in (FakeEmbedder(), FailingEmbedder()):
        result = await searcher(engine, indexed, embedder).search("zanzibar", PRIVATE, k=20)
        assert not any(c.path.startswith("Private/") for c in result.chunks)

    # Sanity: the owner scope does find it.
    owner = await s.search("zanzibar", Scope.owner())
    assert owner.chunks[0].path.startswith("Private/")


async def test_exclude_globs_apply_at_query_time(engine, indexed, make_settings):
    # Notes indexed before a glob was excluded must not surface even before the purge runs.
    s = searcher(engine, make_settings(exclude_globs=["Private/**"]))
    result = await s.search("zanzibar", Scope.owner(), k=20)
    assert not any(c.path.startswith("Private/") for c in result.chunks)


async def test_filters(engine, indexed):
    s = searcher(engine, indexed)
    by_folder = await s.search("spice", Scope.owner(), SearchFilters(folder="Bulk"), k=20)
    assert by_folder.chunks and all(c.path.startswith("Bulk/") for c in by_folder.chunks)
    by_tag = await s.search("spice", Scope.owner(), SearchFilters(tags=("#Travel",)), k=20)
    assert [c.path for c in by_tag.chunks] == ["Travel/trip.md"]


async def test_degraded_modes(engine, indexed):
    no_embed = await searcher(engine, indexed, FailingEmbedder()).search("spice", Scope.owner())
    assert "embed" in no_embed.degraded and no_embed.chunks
    assert no_embed.candidates["vector"] == 0

    no_rerank = await searcher(engine, indexed, reranker=FailingReranker()).search(
        "spice", Scope.owner(), k=20
    )
    assert "rerank" in no_rerank.degraded and len(no_rerank.chunks) > 8


async def test_rerank_disabled_skips_the_call_and_is_not_degraded(engine, indexed):
    off = indexed.model_copy(update={"rerank_enabled": False})
    result = await searcher(engine, off, reranker=FailingReranker()).search(
        "spice note", Scope.owner(), k=20
    )
    base = await searcher(engine, indexed).search("spice note", Scope.owner(), k=20)
    assert result.degraded == []
    assert "rerank" not in result.timings_ms
    assert [c.chunk_id for c in result.chunks] == [c.chunk_id for c in base.chunks]
    assert Searcher.from_settings(engine, off).reranker is None


async def test_rerank_order_and_per_note_cap(engine, indexed):
    s = searcher(engine, indexed)
    base = await s.search("spice note", Scope.owner(), k=20)
    reranked = await searcher(engine, indexed, reranker=ReverseReranker()).search(
        "spice note", Scope.owner(), k=20
    )
    assert reranked.degraded == []
    assert [c.chunk_id for c in reranked.chunks] == [c.chunk_id for c in base.chunks][::-1]
    assert len(reranked.chunks) <= 20
    per_note: dict = {}
    for c in reranked.chunks:
        per_note[c.note_id] = per_note.get(c.note_id, 0) + 1
    assert max(per_note.values()) <= indexed.max_chunks_per_note


PATHS = [
    "a.md", "Private/x.md", "Private/Sub/y.md", "PrivateNotes.md", "Notes/Private/z.md",
    "Projects/2024/plan.md", "Projects/plan.md", "weird [x] (1).md", "a+b^c$.md", "Ünïcode/ß.md",
]  # fmt: skip
GLOBS = [
    "**", "Private/**", "Private", "**/Private/**", "Projects/*/plan.md", "Projects/**/plan.md",
    "*.md", "weird [x] (1).md", "a+b^c$.md", "?.md", "Ünïcode/**",
]  # fmt: skip


async def test_glob_regex_parity_with_postgres(engine):
    async with engine.connect() as conn:
        for g in GLOBS:
            regex = glob_to_regex(g)
            for p in PATHS:
                in_pg = (
                    await conn.execute(text("SELECT CAST(:p AS text) ~ :r"), {"p": p, "r": regex})
                ).scalar_one()
                assert in_pg == bool(re.match(regex, p)), (g, p)
