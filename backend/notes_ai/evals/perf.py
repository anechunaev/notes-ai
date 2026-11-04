"""p95 time to first token per route (M6 acceptance, §5.1), `notes-ai perf` / `make perf`.

Runs the questions of `evals/perf.yaml` through the real agent (same `runtime()` as the api), one
session each, on a copy of the fixture vault (writes land there; their ingest jobs are dropped).
Models are warmed up first (prewarm + one throwaway turn), so this measures a warm model, the
state the targets are set for. Each run is classified by the route it actually took, from
`runs.route`, and its `runs.ttft_ms` (message taken → first answer token) is the sample.
"""

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.evals.runner import EVAL_SCOPES, eval_settings, reset_vault
from notes_ai.orchestrator.runtime import prewarm, runtime
from notes_ai.policy import clients
from notes_ai.policy.clients import load_client
from notes_ai.sessions import store

ROUTES = ("chat", "retrieve", "act")


def p95(values: list[int]) -> int | None:
    """Nearest-rank 95th percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


@dataclass
class PerfReport:
    targets: dict[str, int]
    samples: dict[str, list[int]] = field(default_factory=lambda: {r: [] for r in ROUTES})
    failed: list[dict[str, Any]] = field(default_factory=list)
    misrouted: list[dict[str, Any]] = field(default_factory=list)

    def rows(self) -> list[dict[str, Any]]:
        out = []
        for route in ROUTES:
            values = self.samples[route]
            value, target = p95(values), self.targets.get(route)
            out.append(
                {
                    "route": route,
                    "n": len(values),
                    "p50_ms": sorted(values)[len(values) // 2] if values else None,
                    "p95_ms": value,
                    "target_ms": target,
                    "passed": value is not None and target is not None and value <= target,
                }
            )
        return out

    @property
    def passed(self) -> bool:
        return all(r["passed"] for r in self.rows()) and not self.failed

    def render(self) -> str:
        lines = [f"{'route':<9} {'n':>3} {'p50':>7} {'p95':>7} {'target':>7}  result"]
        for r in self.rows():
            fmt = lambda v: "—" if v is None else f"{v / 1000:.2f}s"  # noqa: E731
            result = "ok" if r["passed"] else "FAIL"
            lines.append(
                f"{r['route']:<9} {r['n']:>3} {fmt(r['p50_ms']):>7} {fmt(r['p95_ms']):>7} "
                f"{fmt(r['target_ms']):>7}  {result}"
            )
        for m in self.misrouted:
            route, listed = m["route"], m["expected"]
            lines.append(f"note: routed {route!r}, listed as {listed!r}: {m['question']}")
        for f in self.failed:
            lines.append(f"failed run ({f['error_code']}): {f['question']}")
        lines.append("PASSED" if self.passed else "FAILED")
        return "\n".join(lines)


def load(path: Path) -> tuple[dict[str, int], list[tuple[str, str]]]:
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    targets = {k: int(v) for k, v in spec["targets_ms"].items()}
    questions = [(route, q) for route in ROUTES for q in spec["questions"].get(route, [])]
    return targets, questions


async def measure(
    settings: Settings, engine: AsyncEngine, cases: Path, *, fixture: Path, repeat: int = 1,
    models: Any = None, searcher: Any = None,
) -> PerfReport:  # fmt: skip
    targets, questions = load(cases)
    settings = eval_settings(settings, {})
    reset_vault(fixture, settings.vault_root)
    report = PerfReport(targets)
    async with engine.begin() as conn:
        row, _ = await clients.create_client(
            conn, name="perf", scopes=EVAL_SCOPES, path_allow=["**"], kind="eval"
        )
        client = await load_client(conn, UUID(row["id"]))
    assert client is not None
    async with runtime(settings, engine, models=models, searcher=searcher) as rt:
        if models is None:
            await prewarm(rt.models, rt.searcher, rt.tracker)

        async def ask(question: str) -> Any:
            async with engine.begin() as conn:
                sid = UUID((await store.create_session(conn, client.id))["id"])
            await rt.orchestrator.submit(sid, client, question)
            await rt.orchestrator.wait_idle(sid)
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM ingest_jobs WHERE status = 'queued'"))
                return (
                    await conn.execute(
                        text(
                            "SELECT route, status, error_code, ttft_ms FROM runs "
                            "WHERE session_id = :s"
                        ),  # fmt: skip
                        {"s": sid},
                    )
                ).one()

        await ask("Hello!")  # warm-up turn: loads prompts and caches, not measured
        for _ in range(repeat):
            for expected, question in questions:
                run = await ask(question)
                if run.status != "completed" or run.ttft_ms is None:
                    report.failed.append(
                        {"question": question, "error_code": run.error_code or run.status}
                    )
                    continue
                route = run.route if run.route in ROUTES else expected
                if route != expected:
                    report.misrouted.append(
                        {"question": question, "route": route, "expected": expected}
                    )
                report.samples[route].append(int(run.ttft_ms))
    return report
