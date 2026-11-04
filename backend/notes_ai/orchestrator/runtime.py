"""Wires the chat runtime together: searcher, models, checkpointer, event bus, orchestrator.

Used by the api lifespan, the MCP server and `notes-ai ask`, so every entrypoint runs the same
graph, tools, policy, limits and recorder. `background=True` (the api and mcp servers) also starts
the retention job and, in the api, the model prewarm.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.agent.graph import AgentDeps, SearchBackend, build_graph
from notes_ai.core.config import Settings
from notes_ai.core.retry import RetryPolicy
from notes_ai.obs.degraded import DegradedTracker
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.context import Summarizer
from notes_ai.orchestrator.models import Models, build_models
from notes_ai.orchestrator.recorder import DbRecorder
from notes_ai.orchestrator.runs import Orchestrator
from notes_ai.policy.ratelimit import Limits
from notes_ai.rag.search import Searcher
from notes_ai.sessions.bus import EventBus
from notes_ai.tools.runner import ToolRunner
from notes_ai.vault.fs import VaultFS

log = get_logger(__name__)


@dataclass
class Runtime:
    settings: Settings
    engine: AsyncEngine
    searcher: SearchBackend
    bus: EventBus
    orchestrator: Orchestrator
    tools: ToolRunner
    limits: Limits
    tracker: DegradedTracker
    models: Models


@asynccontextmanager
async def checkpointer(settings: Settings) -> AsyncIterator[AsyncPostgresSaver]:
    """LangGraph's Postgres checkpointer (`thread_id = session_id`) on its own small pool."""
    pool = AsyncConnectionPool(
        settings.psycopg_dsn,
        min_size=1,
        max_size=4,
        open=False,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "options": f"-c statement_timeout={_ms(settings.db_statement_timeout)}",
        },
    )
    await pool.open()
    try:
        yield AsyncPostgresSaver(pool)
    finally:
        await pool.close()


async def setup_checkpointer(settings: Settings) -> None:
    """Create or upgrade the checkpoint tables. Run by `notes-ai migrate` after Alembic."""
    async with await psycopg.AsyncConnection.connect(
        settings.psycopg_dsn, autocommit=True, row_factory=dict_row
    ) as conn:
        await AsyncPostgresSaver(conn).setup()


@asynccontextmanager
async def runtime(
    settings: Settings,
    engine: AsyncEngine,
    *,
    models: Models | None = None,
    searcher: SearchBackend | None = None,
    service: str = "cli",
    background: bool = False,
) -> AsyncIterator[Runtime]:
    tracker = DegradedTracker(engine, service)
    owned_searcher = searcher is None
    if searcher is None:
        searcher = Searcher.from_settings(engine, settings, tracker)
    elif isinstance(searcher, Searcher):
        searcher.tracker = tracker
    models = models or build_models(settings)
    retry = RetryPolicy.from_settings(settings)
    drain = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    try:
        async with checkpointer(settings) as saver:
            recorder = DbRecorder(engine)
            vault = VaultFS(settings.vault_root, settings.exclude_globs, settings.max_note_bytes)
            tools = ToolRunner(engine, vault, settings, searcher, recorder)
            limits = Limits(settings, engine)
            deps = AgentDeps(
                models=models,
                searcher=searcher,
                recorder=recorder,
                tools=tools,
                history_turns=settings.history_turns,
                retrieval_k=settings.retrieval_k,
                max_steps=settings.max_steps,
                llm_first_token_s=settings.llm_first_token_timeout.total_seconds(),
                llm_total_s=settings.llm_timeout.total_seconds(),
                router_s=settings.router_timeout.total_seconds(),
                retry=retry,
                tracker=tracker,
                tool_output_max_chars=settings.tool_output_max_chars,
                num_ctx=settings.num_ctx,
                drain=drain,
            )
            summarizer = Summarizer(
                engine, settings, models.utility, models.router_label, recorder, retry
            )
            bus = EventBus(engine, settings.psycopg_dsn, tracker)
            await bus.start()
            orchestrator = Orchestrator(
                engine, build_graph(deps, saver), bus, settings,
                model_name=models.chat_name, tools=tools, limits=limits,
                summarizer=summarizer, drain=drain,
            )  # fmt: skip
            await orchestrator.start()
            if background:
                from notes_ai.orchestrator.retention import Retention

                retention = Retention(engine, vault, settings)
                tasks.append(asyncio.create_task(retention.loop(), name="retention"))
                if service == "api" and settings.prewarm:
                    tasks.append(
                        asyncio.create_task(prewarm(models, searcher, tracker), name="prewarm")
                    )
            try:
                yield Runtime(
                    settings, engine, searcher, bus, orchestrator, tools, limits, tracker, models
                )
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                await orchestrator.close()
                await bus.stop()
    finally:
        if owned_searcher and isinstance(searcher, Searcher):
            await searcher.aclose()


async def prewarm(models: Models, searcher: SearchBackend, tracker: DegradedTracker) -> None:
    """Load the chat model and the embedder on the GPU host (§5.1): the first question then
    doesn't pay the model load. Failures only feed the degraded banner."""
    from langchain_core.messages import HumanMessage

    try:
        chat = models.chat
        if "num_predict" in type(chat).model_fields:  # Ollama: one token is enough to load it
            chat = chat.model_copy(update={"num_predict": 1})
        await asyncio.wait_for(chat.ainvoke([HumanMessage("ok")]), 120)
        await tracker.report("llm", ok=True)
        log.info("prewarm.llm_ok")
    except Exception as exc:
        log.warning("prewarm.llm_failed", error=str(exc)[:200])
        await tracker.report("llm", ok=False, detail=f"prewarm: {exc}"[:300])
    queries = getattr(searcher, "queries", None)
    if queries is not None:
        try:
            await asyncio.wait_for(queries.embedder.embed(["warm up"]), 60)
            await tracker.report("embed", ok=True)
            log.info("prewarm.embed_ok")
        except Exception as exc:
            log.warning("prewarm.embed_failed", error=str(exc)[:200])
            await tracker.report("embed", ok=False, detail=f"prewarm: {exc}"[:300])


def _ms(value) -> int:
    return int(value.total_seconds() * 1000)
