import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
import respx

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.evals.retrieval import Expected, RetrievalCase, score_case
from notes_ai.ingest.embed import OllamaEmbedder, QueryEmbeddingCache
from notes_ai.ingest.reconcile import plan_reconcile
from notes_ai.ingest.watcher import Debouncer
from notes_ai.rag.fusion import cap_per_group, rrf
from notes_ai.rag.rerank import TEIReranker
from notes_ai.rag.search import RetrievedChunk

OLLAMA = "http://ollama.test:11434"
TEI = "http://rerank.test"


def test_rrf_scores_keeps_single_branch_hits_and_breaks_ties():
    fused = rrf({"lex": ["a", "b"], "vec": ["b", "c"]}, k=60)
    assert [x for x, _ in fused] == ["b", "a", "c"]
    assert fused[0][1] == pytest.approx(1 / 62 + 1 / 61)
    # Equal scores are ordered by key.
    assert [x for x, _ in rrf({"lex": ["z"], "vec": ["y"]})] == ["y", "z"]
    assert [x for x, _ in rrf({"lex": ["a", "b"]}, weights={"lex": 2.0})] == ["a", "b"]


def test_cap_per_group():
    items = [("n1", 1), ("n1", 2), ("n2", 3), ("n1", 4), ("n1", 5)]
    assert cap_per_group(items, key=lambda x: x[0], cap=3) == items[:4]


@respx.mock
async def test_embedder_batches_and_errors():
    route = respx.post(f"{OLLAMA}/api/embed").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={"embeddings": [[0.1, 0.2]] * len(__import__("json").loads(req.content)["input"])},
        )
    )
    emb = OllamaEmbedder(OLLAMA, "bge-m3", 2, batch_size=2)
    assert len(await emb.embed(["a", "b", "c"])) == 3
    assert route.call_count == 2

    respx.post(f"{OLLAMA}/api/embed").respond(503)
    with pytest.raises(NotesAIError) as exc:
        await emb.embed(["a"])
    assert exc.value.code == ErrorCode.UPSTREAM_UNAVAILABLE and exc.value.retryable

    respx.post(f"{OLLAMA}/api/embed").respond(json={"embeddings": [[1.0, 2.0, 3.0]]})
    with pytest.raises(NotesAIError):
        await emb.embed(["wrong dim"])


async def test_query_cache():
    class Counting:
        model = "m"
        calls = 0

        async def embed(self, texts):
            self.calls += 1
            return [[1.0]]

    inner = Counting()
    cache = QueryEmbeddingCache(inner, maxsize=1)
    await cache.embed_query("Hello  World")
    await cache.embed_query("hello world")
    assert inner.calls == 1
    await cache.embed_query("other")
    await cache.embed_query("hello world")
    assert inner.calls == 3


@respx.mock
async def test_reranker_scores_in_input_order():
    respx.post(f"{TEI}/rerank").respond(
        json=[{"index": 1, "score": 0.9}, {"index": 0, "score": 0.1}]
    )
    assert await TEIReranker(TEI).rerank("q", ["a", "b"]) == [0.1, 0.9]

    def by_length(req):
        n = len(__import__("json").loads(req.content)["texts"])
        assert n <= 32
        return httpx.Response(200, json=[{"index": i, "score": float(n)} for i in range(n)])

    respx.post(f"{TEI}/rerank").mock(side_effect=by_length)
    assert await TEIReranker(TEI).rerank("q", ["t"] * 40) == [32.0] * 32 + [8.0] * 8
    respx.post(f"{TEI}/rerank").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(NotesAIError) as exc:
        await TEIReranker(TEI).rerank("q", ["a"])
    assert exc.value.code == ErrorCode.UPSTREAM_UNAVAILABLE


async def test_debouncer_coalesces_per_path():
    fired: list[str] = []

    async def fire(key):
        fired.append(key)

    d = Debouncer(0.05, fire)
    for _ in range(5):
        d.touch("a.md")
        await asyncio.sleep(0.01)
    d.touch("b.md")
    await asyncio.sleep(0.15)
    assert sorted(fired) == ["a.md", "b.md"]
    d.touch("c.md")
    await d.flush()
    assert fired[-1] == "c.md" and d.pending == 0


T0 = datetime(2026, 1, 1, tzinfo=UTC)


def test_plan_reconcile_diff_and_guard():
    index = {f"n{i}.md": (10, T0) for i in range(10)}
    disk = {**{f"n{i}.md": (10, T0) for i in range(1, 10)}, "new.md": (5, T0), "n1.md": (11, T0)}

    def always(_):
        return True

    plan = plan_reconcile(disk, index, always, ratio=0.2, floor=5)
    assert plan.upsert == ["n1.md", "new.md"] and plan.delete == ["n0.md"] and not plan.held

    half = {f"n{i}.md": (10, T0) for i in range(5)}
    held = plan_reconcile(half, index, always, ratio=0.2, floor=5)
    assert held.held and len(held.delete) == 5
    assert not plan_reconcile(half, index, always, ratio=0.2, floor=6).held
    assert not plan_reconcile(half, index, always, ratio=0.2, floor=5, allow_mass_delete=True).held

    assert plan_reconcile(None, index, always, ratio=0.2, floor=5).held

    # Newly excluded notes are purged without counting toward the guard.
    purge = plan_reconcile(half, index, lambda p: p < "n5", ratio=0.2, floor=1)
    assert purge.purge == [f"n{i}.md" for i in range(5, 10)] and not purge.held

    # Notes indexed by an older INDEX_VERSION are re-indexed even when unchanged on disk.
    same = {f"n{i}.md": (10, T0) for i in range(10)}
    stale = plan_reconcile(same, index, always, ratio=0.2, floor=5, outdated=frozenset({"n3.md"}))
    assert stale.upsert == ["n3.md"]


def chunk(path: str, *heading: str, via: str = "search") -> RetrievedChunk:
    return RetrievedChunk(uuid4(), uuid4(), path, "t", list(heading), 1, 2, "x", 1.0, "h", via)


def test_retrieval_metrics():
    case = RetrievalCase(
        "c1", "q", [Expected("a.md", "Ideas"), Expected("b.md")], must_not_return=["Private/**"]
    )
    res = score_case(
        case, [chunk("x.md"), chunk("a.md", "Top", "Ideas"), chunk("Private/s.md")], k=8
    )
    assert res.recall == 0.5 and res.mrr == 0.5
    assert res.leaked == ["Private/s.md"]
    assert res.missed == ["b.md#"]
    assert 0 < res.ndcg < 1
    assert score_case(case, [chunk("a.md", "Other")], k=8).recall == 0

    # Folder-expanded siblings count on top of the k ranked chunks: they are evidence too.
    ranked = [chunk(f"r{i}.md") for i in range(3)]
    expanded = score_case(case, [*ranked, chunk("b.md", via="folder")], k=2)
    assert expanded.missed == ["a.md#Ideas"] and expanded.recall == 0.5
