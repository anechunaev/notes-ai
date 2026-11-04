"""Failure review (§3.3): `notes-ai report` groups the window's failed runs, 👎 messages, rejected
approvals and undos by error code, route and tool, with links to their sessions.

"Weekly" is the default 7-day window; scheduling it (cron) is left to the operator.
`draft_cases` turns representative runs into YAML case skeletons to curate into `evals/cases/`.
"""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.obs import metrics

EXAMPLES_PER_GROUP = 3


async def failures(
    conn: AsyncConnection, days: int = 7, web_url: str = "http://127.0.0.1:5173"
) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=days)
    rows = await conn.execute(
        text(
            """
            WITH failed AS (
                SELECT 'failed_run' AS kind, r.id AS run_id, r.session_id, r.started_at AS at,
                       coalesce(r.error_code, 'unknown') AS code, r.route, NULL::text AS tool,
                       NULL::text AS comment
                FROM runs r WHERE r.status = 'failed' AND r.started_at >= :since
            ), down AS (
                SELECT 'thumbs_down', f.run_id, m.session_id, f.created_at, 'thumbs_down',
                       r.route, NULL, f.comment
                FROM feedback f JOIN messages m ON m.id = f.message_id
                LEFT JOIN runs r ON r.id = f.run_id
                WHERE f.rating = 'down' AND f.created_at >= :since
            ), rejected AS (
                SELECT 'rejected_approval', a.run_id, a.session_id, a.decided_at, a.status,
                       r.route, a.tool, a.comment
                FROM approvals a LEFT JOIN runs r ON r.id = a.run_id
                WHERE a.status IN ('rejected', 'stale', 'expired')
                  AND coalesce(a.decided_at, a.expires_at) >= :since
            ), undone AS (
                SELECT 'undo', v.run_id, v.session_id, u.created_at, 'undone_' || v.reason,
                       r.route, NULL, NULL
                FROM note_versions v JOIN note_versions u ON u.change_id = v.undone_by
                LEFT JOIN runs r ON r.id = v.run_id
                WHERE u.created_at >= :since
            )
            SELECT * FROM failed UNION ALL SELECT * FROM down
            UNION ALL SELECT * FROM rejected UNION ALL SELECT * FROM undone
            ORDER BY at DESC
            """
        ),
        {"since": since},
    )
    items = [dict(r._mapping) for r in rows]
    run_ids = [i["run_id"] for i in items if i["run_id"] is not None]
    tools_by_run: dict[Any, list[str]] = {}
    questions: dict[Any, str] = {}
    if run_ids:
        for r in await conn.execute(
            text(
                """
                SELECT t.run_id, t.tool FROM tool_calls t JOIN steps s ON s.id = t.step_id
                WHERE t.run_id = ANY(:ids) ORDER BY s.seq
                """
            ),
            {"ids": run_ids},
        ):
            tools_by_run.setdefault(r.run_id, []).append(r.tool)
        for r in await conn.execute(
            text(
                """
                SELECT r.id, m.content FROM runs r JOIN messages m ON m.id = r.trigger_message_id
                WHERE r.id = ANY(:ids)
                """
            ),
            {"ids": run_ids},
        ):
            questions[r.id] = r.content

    groups: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for i in items:
        tools = tools_by_run.get(i["run_id"], [])
        tool = i["tool"] or (tools[-1] if tools else "—")
        key = (i["kind"], i["code"], i["route"] or "—", tool)
        g = groups.setdefault(
            key,
            {
                "kind": key[0],
                "code": key[1],
                "route": key[2],
                "tool": key[3],
                "count": 0,
                "examples": [],
            },
        )
        g["count"] += 1
        if len(g["examples"]) < EXAMPLES_PER_GROUP:
            g["examples"].append(
                {
                    "at": i["at"].isoformat() if i["at"] else None,
                    "run_id": str(i["run_id"]) if i["run_id"] else None,
                    "session_url": f"{web_url.rstrip('/')}/s/{i['session_id']}",
                    "question": (questions.get(i["run_id"]) or "")[:300] or None,
                    "tools": tools,
                    "comment": i["comment"],
                }
            )
    ordered = sorted(groups.values(), key=lambda g: (-g["count"], g["kind"], g["code"]))
    return {
        "window": {"days": days, "since": since.isoformat()},
        "totals": {
            kind: sum(g["count"] for g in ordered if g["kind"] == kind)
            for kind in ("failed_run", "thumbs_down", "rejected_approval", "undo")
        },
        "groups": ordered,
        "metrics": await metrics.summary(conn, days=days),
    }


def render(report: dict[str, Any]) -> str:
    m = report["metrics"]
    pct = lambda v: "—" if v is None else f"{v * 100:.0f}%"  # noqa: E731
    lines = [
        f"# Failure review, last {report['window']['days']} days",
        "",
        f"runs {m['runs']['total']} · completion {pct(m['runs']['completion_rate'])} · "
        f"resolved {pct(m['runs']['resolved_rate'])} · tool success "
        f"{pct(m['tools']['success_rate'])} · reject rate {pct(m['approvals']['reject_rate'])} · "
        f"undo rate {pct(m['changes']['undo_rate'])} · 👍 {m['feedback']['up']} 👎 "
        f"{m['feedback']['down']}",
        "",
    ]
    if not report["groups"]:
        lines.append("Nothing to review.")
    for g in report["groups"]:
        lines.append(
            f"## {g['count']}× {g['kind']} · {g['code']} · route {g['route']} · tool {g['tool']}"
        )
        for ex in g["examples"]:
            q = f" “{ex['question']}”" if ex["question"] else ""
            c = f" — {ex['comment']}" if ex["comment"] else ""
            lines.append(f"- {ex['session_url']} run {ex['run_id'] or '—'}{q}{c}")
        lines.append("")
    return "\n".join(lines)


def draft_cases(report: dict[str, Any], out_dir: Path) -> Path | None:
    """One case skeleton per group with a question, ready to curate (expected left as TODO)."""
    drafts = []
    for g in report["groups"]:
        ex = next((e for e in g["examples"] if e["question"]), None)
        if ex is None:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", f"{g['kind']}-{g['code']}-{g['tool']}".lower()).strip("-")
        drafts.append(
            {
                "id": f"draft-{slug}-{(ex['run_id'] or '')[-6:]}",
                "scenario": "act" if g["route"] == "act" or g["tool"] != "—" else "answer",
                "input": ex["question"],
                "note": f"from {g['kind']} {g['code']} ({ex['session_url']}). TODO: anonymize, "
                "fill expected.",
                "expected": {"answer": "TODO"},
            }
        )
    if not drafts:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"drafts-{datetime.now(UTC):%Y%m%d}.yaml"
    path.write_text(yaml.safe_dump(drafts, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path
