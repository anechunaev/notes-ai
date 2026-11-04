"""`ingest_jobs` queue: at most one queued job per path, claimed with `FOR UPDATE SKIP LOCKED`."""

import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

# `folder` jobs name a folder, not a note: a file and a folder can't share a path.
Reason = Literal["event", "reconcile", "reembed", "delete", "folder"]
MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 60.0


@dataclass(frozen=True)
class Job:
    id: int
    path: str
    reason: Reason
    attempts: int


async def enqueue(
    conn: AsyncConnection, path: str, reason: Reason, delay: timedelta = timedelta(0)
) -> None:
    """Queue `path`. If a job is already queued, keep it but take the later availability time,
    so a burst of events for one path collapses into one job."""
    await conn.execute(
        text(
            "INSERT INTO ingest_jobs (path, reason, available_at) "
            "VALUES (:path, :reason, now() + :delay) "
            "ON CONFLICT (path) WHERE status = 'queued' DO UPDATE SET "
            "reason = EXCLUDED.reason, "
            "available_at = GREATEST(ingest_jobs.available_at, EXCLUDED.available_at)"
        ),
        {"path": path, "reason": reason, "delay": delay},
    )


async def enqueue_many(
    conn: AsyncConnection, paths: list[str], reason: Reason, delay: timedelta = timedelta(0)
) -> None:
    for path in paths:
        await enqueue(conn, path, reason, delay)


async def claim(engine: AsyncEngine) -> Job | None:
    async with engine.begin() as conn:
        row = (
            await conn.execute(
                text(
                    "UPDATE ingest_jobs SET status = 'running', attempts = attempts + 1 "
                    "WHERE id = (SELECT id FROM ingest_jobs "
                    "  WHERE status = 'queued' AND available_at <= now() "
                    "  ORDER BY available_at, id LIMIT 1 FOR UPDATE SKIP LOCKED) "
                    "RETURNING id, path, reason, attempts"
                )
            )
        ).one_or_none()
    return Job(row.id, row.path, row.reason, row.attempts) if row else None


async def complete(engine: AsyncEngine, job: Job) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE ingest_jobs SET status = 'done', last_error = NULL WHERE id = :id"),
            {"id": job.id},
        )


def backoff(attempt: int) -> timedelta:
    """Exponential backoff with full jitter (§4.1)."""
    cap = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** max(0, attempt - 1))
    return timedelta(seconds=random.uniform(0, cap) + 0.5)


async def retry(
    engine: AsyncEngine,
    job: Job,
    error: str,
    *,
    count_attempt: bool = True,
    delay: timedelta | None = None,
) -> bool:
    """Requeue `job` after a backoff. Returns False (and marks it failed) once attempts run out.

    Upstream outages (`count_attempt=False`) never exhaust the job: it waits for the dependency.
    A newer queued job for the same path supersedes this one.
    """
    attempts = job.attempts if count_attempt else job.attempts - 1
    if count_attempt and attempts >= MAX_ATTEMPTS:
        await _finish(engine, job, "failed", error, attempts)
        return False
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE ingest_jobs SET status = 'done', last_error = :err "
                "WHERE id = :id AND EXISTS (SELECT 1 FROM ingest_jobs o "
                "  WHERE o.path = :path AND o.status = 'queued' AND o.id <> :id)"
            ),
            {"id": job.id, "path": job.path, "err": f"superseded: {error}"[:2000]},
        )
        await conn.execute(
            text(
                "UPDATE ingest_jobs SET status = 'queued', attempts = :attempts, "
                "last_error = :err, available_at = now() + :delay "
                "WHERE id = :id AND status = 'running'"
            ),
            {
                "id": job.id,
                "attempts": attempts,
                "err": error[:2000],
                "delay": delay if delay is not None else backoff(max(job.attempts, 1)),
            },
        )
    return True


async def _finish(engine: AsyncEngine, job: Job, status: str, error: str, attempts: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE ingest_jobs SET status = :status, last_error = :err, attempts = :attempts "
                "WHERE id = :id"
            ),
            {"id": job.id, "status": status, "err": error[:2000], "attempts": attempts},
        )


async def reset_stale_running(engine: AsyncEngine) -> int:
    """Jobs left `running` by a crashed worker go back to the queue (one worker per vault)."""
    async with engine.begin() as conn:
        # A queued job for the same path already covers it; finish the stale one instead.
        await conn.execute(
            text(
                "UPDATE ingest_jobs j SET status = 'done', last_error = 'superseded after restart' "
                "WHERE status = 'running' AND EXISTS (SELECT 1 FROM ingest_jobs o "
                "  WHERE o.path = j.path AND o.status = 'queued')"
            )
        )
        result = await conn.execute(
            text("UPDATE ingest_jobs SET status = 'queued' WHERE status = 'running'")
        )
    return result.rowcount


async def has_ready_jobs(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        return bool(
            (
                await conn.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM ingest_jobs "
                        "WHERE status = 'queued' AND available_at <= now())"
                    )
                )
            ).scalar_one()
        )


async def has_pending_jobs(
    engine: AsyncEngine, exclude: set[str] | frozenset[str] = frozenset()
) -> bool:
    async with engine.connect() as conn:
        return bool(
            (
                await conn.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM ingest_jobs "
                        "WHERE status IN ('queued', 'running') AND NOT path = ANY(:exclude))"
                    ),
                    {"exclude": sorted(exclude)},
                )
            ).scalar_one()
        )
