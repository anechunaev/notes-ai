"""Online metrics (§3.2) from Postgres, for `GET /metrics/summary` and `notes-ai report`.

Every rate is `null` when its denominator is zero, so an empty window doesn't read as 0% or 100%.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

Slice = Literal["route", "model", "prompt_version", "tool"]
SLICES: tuple[str, ...] = ("route", "model", "prompt_version", "tool")


def rate(num: Any, den: Any) -> float | None:
    return round(float(num) / float(den), 4) if den else None


def _num(value: Any) -> float | None:
    return None if value is None else round(float(value), 3)


async def summary(conn: AsyncConnection, days: int = 7, by: Slice = "route") -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=days)
    p = {"since": since}

    runs = (
        await conn.execute(
            text(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE status = 'completed') AS completed,
                       count(*) FILTER (WHERE status = 'failed') AS failed,
                       count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
                       count(*) FILTER (WHERE status = 'waiting_approval') AS waiting,
                       count(*) FILTER (WHERE status = 'running') AS running,
                       count(*) FILTER (WHERE resolved) AS resolved,
                       count(*) FILTER (WHERE resolved IS NOT NULL) AS judged,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms) AS ttft_p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY ttft_ms) AS ttft_p95,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS total_p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS total_p95,
                       coalesce(sum(tokens_in), 0) AS tokens_in,
                       coalesce(sum(tokens_out), 0) AS tokens_out,
                       coalesce(sum(cost_usd), 0) AS cost_usd,
                       coalesce(sum(gpu_seconds), 0) AS gpu_seconds
                FROM runs WHERE started_at >= :since
                """
            ),
            p,
        )
    ).one()
    ended = runs.completed + runs.failed + runs.cancelled

    tools = (
        await conn.execute(
            text(
                """
                SELECT count(*) AS calls,
                       count(*) FILTER (WHERE result_status = 'ok') AS ok,
                       count(*) FILTER (WHERE error_code = 'conflict') AS conflicts
                FROM tool_calls t JOIN steps s ON s.id = t.step_id
                WHERE s.started_at >= :since
                """
            ),
            p,
        )
    ).one()
    approvals = (
        await conn.execute(
            text(
                """
                SELECT count(*) FILTER (WHERE status IN ('approved', 'rejected')) AS decided,
                       count(*) FILTER (WHERE status = 'rejected') AS rejected,
                       count(*) FILTER (WHERE status = 'pending') AS pending
                FROM approvals WHERE coalesce(decided_at, expires_at) >= :since
                """
            ),
            p,
        )
    ).one()
    changes = (
        await conn.execute(
            text(
                """
                SELECT count(*) FILTER (WHERE reason <> 'undo') AS applied,
                       count(*) FILTER (WHERE reason <> 'undo' AND undone_by IS NOT NULL)
                           AS undone
                FROM note_versions WHERE created_at >= :since
                """
            ),
            p,
        )
    ).one()
    answers = (
        await conn.execute(
            text(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE meta ? 'citation_repaired') AS repaired,
                       count(*) FILTER (WHERE meta ? 'regenerated') AS regenerated,
                       count(*) FILTER (WHERE meta ? 'uncited') AS uncited
                FROM messages
                WHERE role = 'assistant' AND status = 'done' AND run_id IS NOT NULL
                  AND created_at >= :since
                """
            ),
            p,
        )
    ).one()
    feedback = (
        await conn.execute(
            text(
                """
                SELECT count(*) FILTER (WHERE rating = 'up') AS up,
                       count(*) FILTER (WHERE rating = 'down') AS down
                FROM feedback WHERE created_at >= :since
                """
            ),
            p,
        )
    ).one()
    weekly = await conn.execute(
        text(
            """
            SELECT date_trunc('week', w) AS week,
                   count(f.id) FILTER (WHERE f.rating = 'up') AS up,
                   count(f.id) FILTER (WHERE f.rating = 'down') AS down
            FROM generate_series(date_trunc('week', now()) - interval '7 weeks',
                                 date_trunc('week', now()), interval '1 week') AS w
            LEFT JOIN feedback f ON date_trunc('week', f.created_at) = w
            GROUP BY w ORDER BY w
            """
        )
    )

    return {
        "window": {"days": days, "since": since.isoformat()},
        "runs": {
            "total": runs.total,
            "by_status": {
                "completed": runs.completed,
                "failed": runs.failed,
                "cancelled": runs.cancelled,
                "waiting_approval": runs.waiting,
                "running": runs.running,
            },
            "completion_rate": rate(runs.completed, ended),
            "resolved_rate": rate(runs.resolved, runs.judged),
        },
        "latency_ms": {
            "ttft_p50": _num(runs.ttft_p50),
            "ttft_p95": _num(runs.ttft_p95),
            "total_p50": _num(runs.total_p50),
            "total_p95": _num(runs.total_p95),
        },
        "usage": {
            "tokens_in": int(runs.tokens_in),
            "tokens_out": int(runs.tokens_out),
            "cost_usd": float(runs.cost_usd),
            "gpu_seconds": float(runs.gpu_seconds),
        },
        "tools": {
            "calls": tools.calls,
            "success_rate": rate(tools.ok, tools.calls),
            "conflict_rate": rate(tools.conflicts, tools.calls),
        },
        "approvals": {
            "decided": approvals.decided,
            "pending": approvals.pending,
            "reject_rate": rate(approvals.rejected, approvals.decided),
        },
        "changes": {
            "applied": changes.applied,
            "undone": changes.undone,
            "undo_rate": rate(changes.undone, changes.applied),
        },
        "answers": {
            "total": answers.total,
            "citation_repair_rate": rate(answers.repaired, answers.total),
            "regenerated_rate": rate(answers.regenerated, answers.total),
            "uncited_rate": rate(answers.uncited, answers.total),
        },
        "feedback": {
            "up": feedback.up,
            "down": feedback.down,
            "weekly": [
                {"week": r.week.date().isoformat(), "up": r.up, "down": r.down} for r in weekly
            ],
        },
        "slice": {"by": by, "rows": await slice_rows(conn, since, by)},
        "eval": await latest_eval(conn),
    }


async def slice_rows(conn: AsyncConnection, since: datetime, by: Slice) -> list[dict[str, Any]]:
    if by not in SLICES:
        raise ValueError(f"unknown slice {by!r}")
    if by == "tool":
        rows = await conn.execute(
            text(
                """
                SELECT t.tool AS key, count(*) AS calls,
                       count(*) FILTER (WHERE t.result_status = 'ok') AS ok,
                       count(*) FILTER (WHERE t.error_code = 'conflict') AS conflicts,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY t.latency_ms) AS latency_p95
                FROM tool_calls t JOIN steps s ON s.id = t.step_id
                WHERE s.started_at >= :since
                GROUP BY t.tool ORDER BY calls DESC, t.tool
                """
            ),
            {"since": since},
        )
        return [
            {
                "key": r.key,
                "calls": r.calls,
                "success_rate": rate(r.ok, r.calls),
                "conflict_rate": rate(r.conflicts, r.calls),
                "latency_p95": _num(r.latency_p95),
            }
            for r in rows
        ]
    # `by` is one of three fixed column names (checked above), never user text.
    rows = await conn.execute(
        text(
            f"""
            SELECT coalesce(r.{by}, '—') AS key, count(*) AS runs,
                   count(*) FILTER (WHERE r.status = 'completed') AS completed,
                   count(*) FILTER (WHERE r.status IN ('completed', 'failed', 'cancelled'))
                       AS ended,
                   count(*) FILTER (WHERE r.resolved) AS resolved,
                   count(*) FILTER (WHERE r.resolved IS NOT NULL) AS judged,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY r.ttft_ms) AS ttft_p95,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY r.latency_ms) AS latency_p95,
                   coalesce(sum(r.gpu_seconds), 0) AS gpu_seconds,
                   (SELECT count(*) FROM tool_calls t WHERE t.run_id = ANY(array_agg(r.id)))
                       AS tool_calls,
                   (SELECT count(*) FROM tool_calls t WHERE t.run_id = ANY(array_agg(r.id))
                       AND t.result_status = 'ok') AS tool_ok
            FROM runs r WHERE r.started_at >= :since
            GROUP BY 1 ORDER BY runs DESC, key
            """
        ),
        {"since": since},
    )
    return [
        {
            "key": r.key,
            "runs": r.runs,
            "completion_rate": rate(r.completed, r.ended),
            "resolved_rate": rate(r.resolved, r.judged),
            "ttft_p95": _num(r.ttft_p95),
            "latency_p95": _num(r.latency_p95),
            "gpu_seconds": float(r.gpu_seconds),
            "tool_success_rate": rate(r.tool_ok, r.tool_calls),
        }
        for r in rows
    ]


async def latest_eval(conn: AsyncConnection) -> dict[str, Any] | None:
    row = (
        await conn.execute(
            text(
                """
                SELECT id, started_at, ended_at, status, git_sha, prompt_version, passed,
                       baseline, summary, gates
                FROM eval_runs WHERE status <> 'running'
                ORDER BY started_at DESC LIMIT 1
                """
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return {
        "id": str(row.id),
        "started_at": row.started_at.isoformat(),
        "status": row.status,
        "git_sha": row.git_sha,
        "prompt_version": row.prompt_version,
        "passed": row.passed,
        "baseline": row.baseline,
        "metrics": (row.summary or {}).get("metrics", {}),
        "gates": row.gates or [],
    }
