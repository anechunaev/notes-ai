"""Retention jobs (§2.6, §3.1), run every `retention_interval` by the api and mcp processes.

One process at a time: each pass takes the `retention` advisory lock or skips. A pass:
- purges trashed files older than `trash_ttl` (the file under `.notes-ai/trash/`, then
  `trash_items.purged_at`, audited as `trash.purge`);
- deletes note versions beyond the newest `versions_keep` per note that are also older than
  `versions_min_age`. The newest version of a path and versions of live trash items are kept;
- deletes the step records (and their tool calls) of runs that ended more than `run_retention`
  ago. `runs` and `run_evidence` stay: old citations must keep resolving (§2.8);
- deletes `session_events` older than `events_retention` (clients load messages over REST, so
  only a replay from a month-old event id misses anything), finished ingest jobs older than
  `jobs_retention`, and expired web sessions.
`audit_log` and the eval tables are never touched.
"""

import asyncio
import contextlib
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.errors import NotesAIError
from notes_ai.obs.logging import get_logger
from notes_ai.vault.fs import VaultFS

log = get_logger(__name__)

LOCK_KEY = "retention"
FIRST_PASS_DELAY_S = 60.0  # let startup (sweep, prewarm, reconcile) go first
TRASH_BATCH = 500


class Retention:
    def __init__(self, engine: AsyncEngine, vault: VaultFS, settings: Settings):
        self.engine = engine
        self.vault = vault
        self.settings = settings

    async def loop(self) -> None:
        await asyncio.sleep(FIRST_PASS_DELAY_S)
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("retention.failed")
            await asyncio.sleep(self.settings.retention_interval.total_seconds())

    async def run_once(self) -> dict[str, int] | None:
        """One pass; None if another process holds the lock."""
        async with self.engine.connect() as lock_conn:
            got = (
                await lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"), {"k": LOCK_KEY}
                )
            ).scalar_one()
            await lock_conn.commit()
            if not got:
                return None
            try:
                counts = {"trash": await self.purge_trash()}
                counts.update(await self.prune_rows())
            finally:
                with contextlib.suppress(Exception):
                    await lock_conn.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                        {"k": LOCK_KEY},
                    )
                    await lock_conn.commit()
        if any(counts.values()):
            log.info("retention.done", **counts)
        return counts

    async def purge_trash(self) -> int:
        s = self.settings
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, trash_path, original_path, content_hash FROM trash_items "
                        "WHERE restored_at IS NULL AND purged_at IS NULL "
                        "AND created_at < now() - make_interval(secs => :ttl) "
                        "ORDER BY created_at LIMIT :n"
                    ),
                    {"ttl": s.trash_ttl.total_seconds(), "n": TRASH_BATCH},
                )
            ).all()
        if rows and not await asyncio.to_thread(self.vault.root_ok):
            log.warning("retention.vault_unavailable")  # don't mark purged what we can't see
            return 0
        purged = 0
        for row in rows:
            try:
                await asyncio.to_thread(self.vault.purge_trash, row.trash_path)
            except NotesAIError as exc:
                log.warning("retention.trash_skipped", path=row.trash_path, error=exc.message)
                continue
            async with self.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE trash_items SET purged_at = now() WHERE id = :id"), {"id": row.id}
                )
                await conn.execute(
                    text(
                        "INSERT INTO audit_log (action, target_path, before_hash, outcome) "
                        "VALUES ('trash.purge', :path, :hash, 'applied')"
                    ),
                    {"path": row.original_path, "hash": row.content_hash},
                )
            purged += 1
        return purged

    async def prune_rows(self) -> dict[str, int]:
        s = self.settings
        params: dict[str, Any] = {
            "keep": s.versions_keep,
            "min_age": s.versions_min_age.total_seconds(),
            "runs": s.run_retention.total_seconds(),
            "events": s.events_retention.total_seconds(),
            "jobs": s.jobs_retention.total_seconds(),
        }
        statements = {
            "versions": """
                DELETE FROM note_versions v USING (
                    SELECT change_id, row_number() OVER (
                        PARTITION BY note_path ORDER BY created_at DESC, change_id DESC) AS n
                    FROM note_versions
                ) ranked
                WHERE v.change_id = ranked.change_id AND ranked.n > GREATEST(:keep, 1)
                  AND v.created_at < now() - make_interval(secs => :min_age)
                  AND NOT EXISTS (SELECT 1 FROM trash_items t WHERE t.id = v.trash_item_id
                                  AND t.restored_at IS NULL AND t.purged_at IS NULL)
            """,
            "steps": """
                DELETE FROM steps WHERE run_id IN (
                    SELECT id FROM runs WHERE ended_at < now() - make_interval(secs => :runs))
            """,
            "events": """
                DELETE FROM session_events
                WHERE created_at < now() - make_interval(secs => :events)
            """,
            "jobs": """
                DELETE FROM ingest_jobs WHERE status IN ('done', 'failed')
                  AND created_at < now() - make_interval(secs => :jobs)
            """,
            "web_sessions": "DELETE FROM web_sessions WHERE expires_at < now()",
        }
        counts: dict[str, int] = {}
        for name, sql in statements.items():
            async with self.engine.begin() as conn:
                result = await conn.execute(text(sql), params)
                counts[name] = result.rowcount or 0
        return counts
