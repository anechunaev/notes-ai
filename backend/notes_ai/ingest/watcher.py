"""Filesystem watcher (§4.2): inotify via watchdog, debounced per path.

watchdog delivers events on its own thread; they are handed to the event loop, where a
`Debouncer` coalesces save storms (temp file + rename) into one callback per path after
`ingest_debounce` of quiet. The callback only enqueues a job: the worker decides what the path
needs by looking at the disk.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from watchdog.events import (
    DirDeletedEvent,
    DirMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
    FileSystemMovedEvent,
)
from watchdog.observers import Observer

from notes_ai.obs.logging import get_logger
from notes_ai.vault.guard import IGNORED_DIRS

log = get_logger(__name__)


class Debouncer:
    """Calls `fire(key)` once a key has been quiet for `delay` seconds (last event wins)."""

    def __init__(self, delay: float, fire: Callable[[str], Awaitable[None]]):
        self.delay = delay
        self.fire = fire
        self._handles: dict[str, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task] = set()

    def touch(self, key: str) -> None:
        loop = asyncio.get_running_loop()
        if handle := self._handles.pop(key, None):
            handle.cancel()
        self._handles[key] = loop.call_later(self.delay, self._fire, key)

    def _fire(self, key: str) -> None:
        self._handles.pop(key, None)
        task = asyncio.create_task(self.fire(key))
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            log.error("ingest.debounce_callback_failed", error=repr(exc))

    @property
    def pending(self) -> int:
        return len(self._handles) + len(self._tasks)

    async def flush(self) -> None:
        """Fire everything pending now (shutdown) and wait for the callbacks."""
        for key, handle in list(self._handles.items()):
            handle.cancel()
            self._fire(key)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


def _skip(rel: str) -> bool:
    return any(p in IGNORED_DIRS or p.startswith(".") for p in rel.split("/"))


class _Handler(FileSystemEventHandler):
    def __init__(self, root: Path, loop: asyncio.AbstractEventLoop, on_path, on_rescan):
        self.root = os.path.realpath(root)
        self.loop = loop
        self.on_path = on_path
        self.on_rescan = on_rescan

    def _rel(self, path: str | bytes) -> str | None:
        path = os.fsdecode(path)
        rel = os.path.relpath(path, self.root).replace(os.sep, "/")
        if rel.startswith("..") or rel == "." or _skip(rel):
            return None
        return rel

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type in ("opened", "closed_no_write"):
            return
        if isinstance(event, DirMovedEvent | DirDeletedEvent):
            # A folder rename or delete touches many notes at once; let a scan sort it out.
            self.loop.call_soon_threadsafe(self.on_rescan)
            return
        if event.is_directory:
            return
        paths = [event.src_path]
        if isinstance(event, FileSystemMovedEvent):
            paths.append(event.dest_path)
        for p in paths:
            if (rel := self._rel(p)) and rel.lower().endswith(".md"):
                self.loop.call_soon_threadsafe(self.on_path, rel)


class VaultWatcher:
    def __init__(
        self,
        root: Path,
        debounce_s: float,
        on_settled: Callable[[str], Awaitable[None]],
        on_rescan: Callable[[], None],
    ):
        self.root = root
        self.debouncer = Debouncer(debounce_s, on_settled)
        self.on_rescan = on_rescan
        self._observer: Observer | None = None

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        handler = _Handler(self.root, loop, self.debouncer.touch, self.on_rescan)
        observer = Observer()
        observer.schedule(handler, str(self.root), recursive=True)
        observer.daemon = True
        observer.start()
        self._observer = observer
        log.info("ingest.watcher_started", root=str(self.root))

    async def stop(self) -> None:
        if self._observer is not None:
            self._observer.stop()
            await asyncio.to_thread(self._observer.join, 5)
            self._observer = None
        await self.debouncer.flush()
