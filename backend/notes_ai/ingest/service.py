"""The `ingest` service: heartbeat, watcher, periodic reconcile and the `ingest_jobs` worker.

One process per vault. The watcher and reconcile scan only enqueue paths; the worker claims jobs
(`FOR UPDATE SKIP LOCKED`) and runs `Indexer.process`, or `FolderSummarizer.process` for
`folder` jobs, or `Reembedder.process` for `reembed` jobs (ingest/reembed.py: an `EMBED_MODEL`
change re-embeds the index into a shadow column, then swaps it in). The watcher wakes the worker
directly, so an edit is indexed about `ingest_debounce` after the last write.
"""

import asyncio
import contextlib
import signal
from collections.abc import Callable
from datetime import timedelta

from langchain_core.language_models import BaseChatModel
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.db import dispose_engine, get_engine
from notes_ai.core.errors import NotesAIError
from notes_ai.health import check_db, check_vault
from notes_ai.ingest import queue
from notes_ai.ingest.embed import Embedder, OllamaEmbedder
from notes_ai.ingest.folders import FolderSummarizer
from notes_ai.ingest.index import DeletesHeld, Indexer
from notes_ai.ingest.reconcile import reconcile
from notes_ai.ingest.reembed import Embedding, Reembedder
from notes_ai.ingest.tokens import Counter
from notes_ai.ingest.watcher import VaultWatcher
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.models import build_summary_model
from notes_ai.vault.fs import VaultFS

log = get_logger(__name__)

IDLE_POLL_S = 1.0
HELD_RETRY = timedelta(seconds=60)


class IngestService:
    def __init__(
        self,
        settings: Settings,
        *,
        engine: AsyncEngine | None = None,
        embedder: Embedder | None = None,
        counter: Counter | None = None,
        summary_model: BaseChatModel | None = None,
        allow_mass_delete: bool = False,
        make_embedder: Callable[[Embedding], Embedder] | None = None,
    ):
        self.settings = settings
        self.engine = engine or get_engine()
        self.vault = VaultFS(settings.vault_root, settings.exclude_globs, settings.max_note_bytes)
        self.embedder = embedder or OllamaEmbedder.from_settings(settings)
        if make_embedder is None:
            make_embedder = (lambda _: self.embedder) if embedder else _ollama_factory(settings)
        self.make_embedder = make_embedder
        self.reembedder = Reembedder(self.engine, settings, make_embedder)
        self.allow_mass_delete = allow_mass_delete
        self.indexer = Indexer(
            self.engine, self.vault, self.embedder, settings, counter, allow_mass_delete
        )
        self.summarizer = FolderSummarizer(
            self.engine,
            summary_model or build_summary_model(settings),
            self.embedder,
            settings,
            self.indexer.count,
        )
        self.watcher: VaultWatcher | None = None
        self._wake = asyncio.Event()
        self._rescan = asyncio.Event()
        self._degraded: set[str] = set()  # upstream dependencies currently failing
        # Paths waiting on the guard or on an upstream outage; `drain()` doesn't wait for them.
        self._parked: set[str] = set()

    # Watcher → queue

    async def on_settled(self, rel: str) -> None:
        exists = await asyncio.to_thread(lambda: (self.vault.root / rel).is_file())
        async with self.engine.begin() as conn:
            if exists:
                await queue.enqueue(conn, rel, "event")
            else:
                # Held for the move window so the other half of a rename claims the note id.
                await queue.enqueue(conn, rel, "delete", self.settings.move_window)
        self._wake.set()

    def request_rescan(self) -> None:
        self._rescan.set()

    def start_watcher(self) -> bool:
        if self.watcher is not None:
            return True
        watcher = VaultWatcher(
            self.settings.vault_root,
            self.settings.ingest_debounce.total_seconds(),
            self.on_settled,
            self.request_rescan,
        )
        try:
            watcher.start()
        except Exception as exc:  # vault not mounted yet: reconcile keeps retrying
            log.warning("ingest.watcher_unavailable", error=str(exc)[:200])
            return False
        self.watcher = watcher
        return True

    async def start_embedding(self) -> None:
        """Index with the embedding the index holds; start a re-embed if the config changed."""
        active = await self.reembedder.start()
        if active.model != self.indexer.embedder.model:
            self._use(self.make_embedder(active))
        await self._maybe_swap()

    def _use(self, embedder: Embedder) -> None:
        self.indexer.embedder = embedder
        self.summarizer.embedder = embedder

    async def _maybe_swap(self) -> None:
        if await self.reembedder.maybe_swap():
            self._use(self.reembedder.embedder)

    # Worker

    async def process_one(self) -> bool:
        job = await queue.claim(self.engine)
        if job is None:
            return False
        # A folder job needs the summary model (and the embedder); a note job the embedder.
        dependency = "llm" if job.reason == "folder" else "embed"
        try:
            if job.reason == "folder":
                outcome = await self.summarizer.process(job.path)
            elif job.reason == "reembed":
                outcome = f"reembedded {await self.reembedder.process(job.path)}"
            else:
                outcome = await self.indexer.process(job.path)
                if self.reembedder.pending is not None:  # keep the shadow column current
                    await self.reembedder.process(job.path)
        except DeletesHeld as exc:
            log.info("ingest.delete_held", path=job.path, reason=str(exc))
            self._parked.add(job.path)
            await queue.retry(
                self.engine, job, f"held: {exc}", count_attempt=False, delay=HELD_RETRY
            )
            return True
        except NotesAIError as exc:
            if exc.retryable:
                if dependency not in self._degraded:
                    log.warning("ingest.degraded", dependency=dependency, error=exc.message[:200])
                    self._degraded.add(dependency)
                self._parked.add(job.path)
                await queue.retry(self.engine, job, exc.message, count_attempt=False)
            else:
                log.warning("ingest.job_error", path=job.path, code=exc.code, error=exc.message)
                await queue.retry(self.engine, job, f"{exc.code}: {exc.message}")
            return True
        except Exception as exc:
            log.exception("ingest.job_failed", path=job.path)
            await queue.retry(self.engine, job, repr(exc))
            return True
        if dependency in self._degraded:
            log.info("ingest.recovered", dependency=dependency)
            self._degraded.discard(dependency)
        self._parked.discard(job.path)
        await queue.complete(self.engine, job)
        log.debug("ingest.job_done", path=job.path, outcome=getattr(outcome, "value", outcome))
        if job.reason == "reembed":
            await self._maybe_swap()
        return True

    async def worker_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                if await self.process_one():
                    continue
            except Exception:
                log.exception("ingest.worker_error")  # DB blip: back off and keep going
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), IDLE_POLL_S)

    async def drain(self) -> None:
        """Process until no job is queued or running, waiting out delayed ones (`--once`).

        Jobs parked by the mass-delete guard or an embedder/LLM outage stay queued for the
        long-running service and don't keep the drain alive.
        """
        while True:
            if await self.process_one():
                continue
            if not await queue.has_pending_jobs(self.engine, exclude=self._parked):
                return
            await asyncio.sleep(0.25)

    async def reconcile_loop(self, stop: asyncio.Event) -> None:
        interval = self.settings.reconcile_interval.total_seconds()
        while not stop.is_set():
            try:
                self.start_watcher()
                await reconcile(
                    self.engine,
                    self.vault,
                    self.settings,
                    allow_mass_delete=self.allow_mass_delete,
                    folder_delay=self.indexer.folder_delay,
                )
                self._wake.set()
            except Exception:
                log.exception("ingest.reconcile_failed")
            self._rescan.clear()
            waiters = [asyncio.create_task(stop.wait()), asyncio.create_task(self._rescan.wait())]
            _, pending = await asyncio.wait(
                waiters, timeout=interval, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            if self._rescan.is_set():
                # Let a folder move finish before scanning.
                await asyncio.sleep(self.settings.ingest_debounce.total_seconds())

    async def heartbeat_loop(self, stop: asyncio.Event) -> None:
        hb = self.settings.ingest_heartbeat_file
        hb.parent.mkdir(parents=True, exist_ok=True)
        interval = self.settings.ingest_heartbeat_interval.total_seconds()
        last_state: tuple[str, str] | None = None
        while not stop.is_set():
            try:
                db, vault = await asyncio.gather(
                    check_db(), check_vault(self.settings.vault_root, "ro")
                )
                status = (db.status, vault.status)
            except Exception as exc:
                status = ("down", "unknown")
                log.warning("ingest.probe_failed", error=str(exc))
            if status != last_state:
                log.info("ingest.status", db=status[0], vault=status[1])
                last_state = status
            # Heartbeat only while the DB is usable, so the container healthcheck reflects it.
            if status[0] != "down":
                hb.touch()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval)

    async def run(self, stop: asyncio.Event) -> None:
        await queue.reset_stale_running(self.engine)
        await self.start_embedding()
        tasks = [
            asyncio.create_task(self.heartbeat_loop(stop)),
            asyncio.create_task(self.reconcile_loop(stop)),
            asyncio.create_task(self.worker_loop(stop)),
        ]
        try:
            await stop.wait()
        finally:
            if self.watcher is not None:
                await self.watcher.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_once(self) -> None:
        await queue.reset_stale_running(self.engine)
        await self.start_embedding()
        self.indexer.folder_delay = timedelta(0)  # one pass: summarize as soon as members settle
        plan = await reconcile(
            self.engine,
            self.vault,
            self.settings,
            allow_mass_delete=self.allow_mass_delete,
            folder_delay=self.indexer.folder_delay,
        )
        await self.drain()
        await self._maybe_swap()
        if self._parked:
            log.warning("ingest.once_incomplete", parked=len(self._parked))
        log.info(
            "ingest.once_done", upsert=len(plan.upsert), delete=len(plan.delete), held=plan.held
        )

    async def aclose(self) -> None:
        for embedder in {id(e): e for e in (self.embedder, self.indexer.embedder)}.values():
            if isinstance(embedder, OllamaEmbedder):
                await embedder.aclose()


def _ollama_factory(settings: Settings) -> Callable[[Embedding], Embedder]:
    def make(embedding: Embedding) -> Embedder:
        if (embedding.model, embedding.dim) == (settings.embed_model, settings.embed_dim):
            return OllamaEmbedder.from_settings(settings)
        return OllamaEmbedder(
            settings.embed_base_url or settings.llm_base_url, embedding.model, embedding.dim,
            batch_size=settings.embed_batch_size, timeout_s=settings.embed_timeout.total_seconds(),
        )  # fmt: skip

    return make


async def run(settings: Settings, *, once: bool = False, allow_mass_delete: bool = False) -> None:
    service = IngestService(settings, allow_mass_delete=allow_mass_delete)
    log.info("ingest.startup", vault=str(settings.vault_root), once=once)
    try:
        if once:
            await service.run_once()
        else:
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop.set)
            await service.run(stop)
    finally:
        await service.aclose()
        await dispose_engine()
        log.info("ingest.shutdown")
