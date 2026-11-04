"""Chaos (M6 acceptance, §4.1): the reranker, the embedder and the LLM fail in every way we can
fake over HTTP (connection refused, hanging past the timeout, 5xx, a malformed reply), and the
documented degraded behaviour follows: RRF order, lexical-only search, retries then the
fallback model or a clean failed run. Each failure is announced as `system.degraded` (and
recorded in `service_state`) and cleared on recovery."""

import asyncio
import socket
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from langchain_ollama import ChatOllama
from sqlalchemy import text

from notes_ai.ingest.embed import OllamaEmbedder
from notes_ai.obs import degraded
from notes_ai.obs.degraded import DegradedTracker
from notes_ai.orchestrator.models import Models
from notes_ai.orchestrator.runtime import runtime
from notes_ai.policy.scope import Scope
from notes_ai.rag.rerank import TEIReranker
from notes_ai.rag.search import Searcher
from notes_ai.sessions import store
from notes_ai.sessions.bus import EventBus
from tests.integration.conftest import URL, FakeEmbedder, word_count, write
from tests.integration.test_chat import ROUTE, cycling, make_client
from tests.integration.test_mcp import tweak

MODES = ("refuse", "hang", "500", "badjson")


class Stub:
    """An HTTP server that fails on demand (`mode`), or answers like TEI/Ollama when `ok`."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.calls = 0
        self.app = FastAPI()

        @self.app.post("/{path:path}")
        async def any_post(path: str, request: Request):
            self.calls += 1
            body = await request.json()
            if self.mode == "hang":
                await asyncio.sleep(30)
            if self.mode == "500":
                return PlainTextResponse("boom", status_code=500)
            if self.mode == "badjson":
                return PlainTextResponse("<html>proxy error</html>", status_code=200)
            if path == "rerank":  # the best score for the last text: a visible reorder
                n = len(body["texts"])
                return JSONResponse([{"index": i, "score": i / n} for i in range(n)])
            if path == "api/embed":
                vectors = await FakeEmbedder().embed(body["input"])
                return JSONResponse({"embeddings": vectors})
            return PlainTextResponse("not found", status_code=404)

    @asynccontextmanager
    async def serve(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=port, log_config=None)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.02)
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            server.force_exit = True
            await task


def dead_url() -> str:
    """A port nothing listens on: connections are refused."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


@pytest.fixture
async def notes(engine, vault, make_settings):
    for i in range(12):  # more candidates than rerank_min_candidates
        write(vault, f"Games/Idea {i}.md", f"# Idea {i}\n\ngame idea number {i} roguelike\n")
    settings = make_settings(chunk_max_tokens=400, rerank_min_candidates=0)
    from notes_ai.ingest.service import IngestService

    await IngestService(settings, embedder=FakeEmbedder(), counter=word_count).run_once()
    return settings


async def degraded_now(engine) -> dict:
    async with engine.connect() as conn:
        return await degraded.current(conn)


async def test_reranker_failures_fall_back_to_rrf_and_recover(engine, notes):
    stub = Stub()
    tracker = DegradedTracker(engine, "test")
    bus = EventBus(engine, URL, tracker)
    await bus.start()
    sub = bus.subscribe_system()
    try:
        async with stub.serve() as url:
            baseline = Searcher(engine, notes, embedder=FakeEmbedder(), reranker=None)
            rrf = [
                c.chunk_id
                for c in (await baseline.search("roguelike game", Scope(("**",), ()))).chunks
            ]
            for mode in MODES:
                stub.mode = mode
                target = dead_url() if mode == "refuse" else url
                searcher = Searcher(
                    engine, notes, embedder=FakeEmbedder(),
                    reranker=TEIReranker(target, timeout_s=0.3), tracker=tracker,
                )  # fmt: skip
                result = await searcher.search("roguelike game", Scope(("**",), ()))
                assert result.rerank == "degraded" and result.degraded == ["rerank"], mode
                assert [c.chunk_id for c in result.chunks] == rrf, mode  # RRF order
                assert "rerank" in await degraded_now(engine)
            event = await asyncio.wait_for(sub.queue.get(), 5)
            assert event["type"] == "system.degraded" and "rerank" in event["payload"]["deps"]

            stub.mode = "ok"
            searcher = Searcher(
                engine, notes, embedder=FakeEmbedder(),
                reranker=TEIReranker(url, timeout_s=1), tracker=tracker,
            )  # fmt: skip
            result = await searcher.search("roguelike game", Scope(("**",), ()))
            assert result.rerank == "ok" and not result.degraded
            assert await degraded_now(engine) == {}
            event = await asyncio.wait_for(sub.queue.get(), 5)
            assert event["payload"]["deps"] == {}
    finally:
        await bus.stop()


async def test_embedder_failures_fall_back_to_lexical(engine, notes):
    stub = Stub()
    tracker = DegradedTracker(engine, "test")
    async with stub.serve() as url:
        for mode in MODES:
            stub.mode = mode
            target = dead_url() if mode == "refuse" else url
            embedder = OllamaEmbedder(target, "fake-bow", 1024, timeout_s=0.3)
            searcher = Searcher(engine, notes, embedder=embedder, reranker=None, tracker=tracker)
            result = await searcher.search("roguelike game", Scope(("**",), ()))
            assert "embed" in result.degraded, mode
            assert result.candidates["vector"] == 0 and result.chunks, mode  # lexical only
            assert "embed" in await degraded_now(engine)
        stub.mode = "ok"
        embedder = OllamaEmbedder(url, "fake-bow", 1024, timeout_s=1)
        searcher = Searcher(engine, notes, embedder=embedder, reranker=None, tracker=tracker)
        result = await searcher.search("another roguelike game", Scope(("**",), ()))
        assert "embed" not in result.degraded and result.candidates["vector"] > 0
        assert "embed" not in await degraded_now(engine)


def ollama(url: str) -> ChatOllama:
    return ChatOllama(model="gpt-oss:20b", base_url=url, client_kwargs={"timeout": 5})


def llm_models(chat, fallback=None) -> Models:
    return Models(
        chat=chat,
        router=cycling(ROUTE),
        utility=cycling("q"),
        chat_name="ollama:gpt-oss:20b",
        fallback=fallback,
        fallback_name="fake:fallback" if fallback else None,
    )


async def ask_once(rt, engine, question="Do I have game ideas?"):
    client = await make_client(engine)
    async with engine.begin() as conn:
        sid = UUID((await store.create_session(conn, client.id))["id"])
    await rt.orchestrator.submit(sid, client, question)
    await rt.orchestrator.wait_idle(sid)
    async with engine.connect() as conn:
        messages = await store.list_messages(conn, sid)
        run = (
            await conn.execute(text("SELECT * FROM runs WHERE session_id = :s"), {"s": sid})
        ).one()
        steps = (
            await conn.execute(
                text("SELECT name, decision FROM steps WHERE run_id = :r ORDER BY seq"),
                {"r": run.id},
            )
        ).all()
    return run, messages[-1], steps


@pytest.mark.parametrize("mode", ["refuse", "500"])
async def test_llm_down_uses_the_fallback_model(engine, notes, mode):
    stub = Stub()
    stub.mode = mode
    settings = tweak(notes, retry_base=0.01, retry_max=0.02)
    fallback = cycling("From the fallback: game ideas [1].")
    async with stub.serve() as url:
        chat = ollama(dead_url() if mode == "refuse" else url)
        searcher = Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None)
        async with runtime(
            settings, engine, models=llm_models(chat, fallback), searcher=searcher
        ) as rt:
            run, answer, steps = await ask_once(rt, engine)
    assert run.status == "completed"
    assert answer["content"].startswith("From the fallback")
    respond = next(s for s in steps if s.name == "respond")
    assert respond.decision["fallback"] == "fake:fallback"
    assert respond.decision["retries"] == 2  # 3 attempts on the primary, then the fallback
    assert respond.decision["model"] == "fake:fallback"  # priced as what actually answered
    if mode == "500":
        assert stub.calls == 3
    assert "llm" in await degraded_now(engine)


async def test_llm_down_without_fallback_fails_the_run_cleanly(engine, notes):
    settings = tweak(notes, retry_base=0.01, retry_max=0.02)
    searcher = Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None)
    async with runtime(
        settings, engine, models=llm_models(ollama(dead_url())), searcher=searcher
    ) as rt:
        run, answer, _ = await ask_once(rt, engine)
    assert (run.status, run.error_code) == ("failed", "upstream_unavailable")
    assert "the language model is unreachable" in answer["content"]
    assert "Nothing in your notes was changed" in answer["content"]


async def test_llm_hanging_before_the_first_token_times_out(engine, notes):
    stub = Stub()
    stub.mode = "hang"
    settings = tweak(notes, llm_first_token_timeout=0.5, retry_attempts=1)
    async with stub.serve() as url:
        searcher = Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None)
        async with runtime(
            settings, engine, models=llm_models(ollama(url)), searcher=searcher
        ) as rt:
            started = asyncio.get_running_loop().time()
            run, answer, _ = await ask_once(rt, engine)
            elapsed = asyncio.get_running_loop().time() - started
    assert (run.status, run.error_code) == ("failed", "timeout")
    assert elapsed < 5
    assert "took too long" in answer["content"]
