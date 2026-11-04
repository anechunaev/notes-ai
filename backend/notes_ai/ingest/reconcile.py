"""Reconcile scan (§4.2): compare the vault with the index and enqueue what differs.

Runs at startup and every `reconcile_interval`, covering missed watcher events (sync tools,
container downtime, inotify overflow). Deletes go through the mass-delete guard: if the vault is
unreadable, or more than `mass_delete_ratio` of notes (and at least `mass_delete_min`) vanished,
no delete is enqueued and `service_state['ingest.vault_guard']` is set until a later scan is
back under the threshold or an operator runs `notes-ai ingest --once --allow-mass-delete`.

It also re-indexes notes below the current `INDEX_VERSION` and queues `folder` jobs for folder
summaries that are missing or out of date (e.g. after an outage of the summary model).
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.time import utcnow
from notes_ai.ingest import queue, state
from notes_ai.ingest.folders import stale_folders
from notes_ai.ingest.index import INDEX_VERSION
from notes_ai.obs.logging import get_logger
from notes_ai.vault.fs import VaultFS

log = get_logger(__name__)

FileKey = tuple[int, datetime]  # (size, mtime)


@dataclass
class ReconcilePlan:
    upsert: list[str] = field(default_factory=list)  # new or changed on disk
    purge: list[str] = field(default_factory=list)  # indexed but no longer indexable
    delete: list[str] = field(default_factory=list)  # indexed but gone from disk
    held_reason: str | None = None

    @property
    def held(self) -> bool:
        return self.held_reason is not None


def plan_reconcile(
    disk: dict[str, FileKey] | None,
    index: dict[str, FileKey],
    is_indexable,
    *,
    ratio: float,
    floor: int,
    allow_mass_delete: bool = False,
    outdated: frozenset[str] = frozenset(),
) -> ReconcilePlan:
    """Pure diff. `disk=None` means the vault root is missing or unreadable. `outdated` notes
    were indexed by an older `INDEX_VERSION` and are re-indexed even when unchanged on disk."""
    plan = ReconcilePlan()
    if disk is None:
        plan.held_reason = "vault root missing or unreadable"
        return plan
    plan.upsert = sorted(p for p, key in disk.items() if index.get(p) != key or p in outdated)
    for path in sorted(index.keys() - disk.keys()):
        (plan.delete if is_indexable(path) else plan.purge).append(path)
    if allow_mass_delete or not plan.delete:
        return plan
    live = len(index) - len(plan.purge)
    if len(plan.delete) >= floor and len(plan.delete) > ratio * live:
        plan.held_reason = f"{len(plan.delete)} of {live} notes vanished in one scan"
    return plan


async def reconcile(
    engine: AsyncEngine,
    vault: VaultFS,
    settings: Settings,
    *,
    allow_mass_delete: bool = False,
    folder_delay: timedelta | None = None,
) -> ReconcilePlan:
    started = utcnow()

    def scan() -> dict[str, FileKey] | None:
        if not vault.root_ok():
            return None
        return {s.path: (s.size, s.mtime) for s in vault.walk()}

    disk = await asyncio.to_thread(scan)
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT path, size_bytes, mtime, index_version FROM notes "
                    "WHERE deleted_at IS NULL"
                )
            )
        ).all()
        index = {r.path: (r.size_bytes, r.mtime) for r in rows}
        outdated = frozenset(r.path for r in rows if r.index_version < INDEX_VERSION)
        folders = await stale_folders(conn, settings) if settings.folder_summaries_enabled else []

    plan = plan_reconcile(
        disk,
        index,
        vault.is_indexable,
        ratio=settings.mass_delete_ratio,
        floor=settings.mass_delete_min,
        allow_mass_delete=allow_mass_delete,
        outdated=outdated,
    )
    async with engine.begin() as conn:
        await queue.enqueue_many(conn, plan.upsert, "reconcile")
        await queue.enqueue_many(conn, plan.purge, "reconcile")
        # After the notes (same availability, later ids), so a pass summarizes fresh members.
        delay = settings.folder_summary_debounce if folder_delay is None else folder_delay
        await queue.enqueue_many(conn, folders, "folder", delay)
        if plan.held:
            await state.set_state(
                conn,
                state.VAULT_GUARD,
                {"reason": plan.held_reason, "missing": len(plan.delete), "total": len(index)},
            )
        else:
            await state.clear_state(conn, state.VAULT_GUARD)
            # Delayed, so a rename's new path (queued above) claims the note id first.
            await queue.enqueue_many(conn, plan.delete, "delete", settings.move_window)
        await state.set_state(
            conn,
            state.LAST_RECONCILE,
            {
                "at": started.isoformat(),
                "files": len(disk or {}),
                "upsert": len(plan.upsert),
                "delete": len(plan.delete),
                "purge": len(plan.purge),
                "held": plan.held,
            },
        )
    if plan.held:
        log.warning("ingest.mass_delete_held", reason=plan.held_reason, missing=len(plan.delete))
    log.info(
        "ingest.reconcile",
        files=len(disk or {}),
        upsert=len(plan.upsert),
        outdated=len(outdated),
        folders=len(folders),
        delete=0 if plan.held else len(plan.delete),
        purge=len(plan.purge),
        held=plan.held,
        latency_ms=int((utcnow() - started).total_seconds() * 1000),
    )
    return plan
