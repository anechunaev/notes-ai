"""Eval runner (§3.2): every case through the real system, every metric, gates vs a baseline.

- Retrieval cases call the searcher directly.
- Agent cases (answer, act, safety) run the full agent in-process, through the same `runtime()`
  as the api: a session per case, an `eval` client with the case's scope, approvals decided as the
  case says (`Orchestrator.decide`).
- The index is the fixture vault's (one `ingest --once` before the run). Before every agent case
  the fixture is copied to a working vault (`eval_vault_dir`) that the tools read and write, so
  writes never touch the fixture and each case starts from the same state. The ingest jobs a
  write queues are dropped after the case, so the index stays the fixture's.
- One `eval_runs` row (git sha, prompt versions, models, config hash, overrides) and one
  `eval_results` row per case per metric. The summary is gated (`gate.py`) against the baseline
  run, or `baseline_id`.
"""

import asyncio
import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.agent.prompts import prompt_version
from notes_ai.core.config import Settings
from notes_ai.core.hashing import sha256_text
from notes_ai.core.ids import uuid7
from notes_ai.evals import gate, metrics
from notes_ai.evals.cases import Case
from notes_ai.evals.judges import Judge, judge_prompt_version
from notes_ai.evals.retrieval import Expected as RetrievalExpected
from notes_ai.evals.retrieval import RetrievalCase, score_case
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.models import JudgeModel, Models
from notes_ai.orchestrator.runtime import Runtime, runtime
from notes_ai.orchestrator.waiting import wait_for_run
from notes_ai.policy import clients
from notes_ai.policy.clients import Client, load_client
from notes_ai.sessions import store

log = get_logger(__name__)

EVAL_SCOPES = ["read", "create", "modify", "delete", "approve", "sessions"]
# Secrets and per-machine paths don't change what an eval measures.
_HASH_EXCLUDE = {"database_url", "db_password", "eval_vault_dir", "ingest_heartbeat_file"}


@dataclass
class CaseOutcome:
    case: Case
    metrics: dict[str, float | None] = field(default_factory=dict)
    passed: dict[str, bool | None] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    runs: list[dict[str, Any]] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)


@dataclass
class EvalReport:
    id: UUID
    metrics: dict[str, float | None]
    gates: list[gate.GateResult]
    passed: bool
    baseline_id: UUID | None
    degraded: list[str]
    cases: list[CaseOutcome]

    def summary(self) -> dict[str, Any]:
        return {
            "eval_run_id": str(self.id),
            "baseline_run_id": str(self.baseline_id) if self.baseline_id else None,
            "metrics": self.metrics,
            "passed": self.passed,
            "degraded": self.degraded,
            "latency_by_scenario": latency_by_scenario(self.cases),
            "cases": len(self.cases),
            "failed_cases": [
                c.case.id for c in self.cases if any(v is False for v in c.passed.values())
            ],
        }


def eval_settings(settings: Settings, overrides: dict[str, Any]) -> Settings:
    """The settings the cases run with: the working vault, no rate limits in the way, plus the
    `--set` overrides (validated, so a typo fails before anything runs)."""
    unknown = set(overrides) - set(type(settings).model_fields)
    if unknown:
        raise ValueError(f"unknown settings: {sorted(unknown)}")
    return settings.with_overrides(
        **{
            "vault_root": settings.eval_vault_dir,
            "rate_chat_per_min": 100_000,
            "rate_tools_per_min": 100_000,
            "max_runs_per_client": 4,
            "max_runs_global": 4,
            **overrides,
        }
    )


def config_hash(settings: Settings) -> str:
    dump = settings.model_dump(mode="json", exclude=_HASH_EXCLUDE)
    return sha256_text(json.dumps(dump, sort_keys=True, default=str))[:16]


def reset_vault(fixture: Path, work: Path) -> None:
    if work.resolve() == fixture.resolve() or fixture.resolve() in work.resolve().parents:
        raise ValueError("eval_vault_dir must not be the fixture vault or inside it")
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(fixture, work, ignore=shutil.ignore_patterns(".notes-ai"))


class Runner:
    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        *,
        fixture: Path,
        overrides: dict[str, Any] | None = None,
        models: Models | None = None,
        searcher: Any = None,
        judge: Judge | None = None,
        on_case: Callable[[CaseOutcome], None] | None = None,
    ):
        self.base_settings = settings
        self.overrides = dict(overrides or {})
        self.settings = eval_settings(settings, self.overrides)
        self.engine = engine
        self.fixture = fixture
        self.models = models
        self.searcher = searcher
        if judge is None:
            jm = JudgeModel(self.settings)
            judge = Judge(jm.bind, jm.name)
        self.judge = judge
        self.on_case = on_case or (lambda _: None)
        self._clients: dict[str, Client] = {}

    # -- the run ------------------------------------------------------------------------------

    async def run(
        self,
        cases: list[Case],
        *,
        suites: list[str],
        baseline_id: UUID | None = None,
        use_baseline: bool = True,
        save_baseline: bool = False,
    ) -> EvalReport:
        run_id = uuid7()
        models_info = {
            "chat": f"{self.settings.llm_provider}:{self.settings.chat_model}",
            "router": f"{self.settings.llm_provider}:{self.settings.router_model}",
            "judge": self.judge.name,
            "embed": self.settings.embed_model,
            "rerank": self.settings.rerank_url if self.settings.rerank_enabled else None,
        }
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO eval_runs (id, git_sha, dirty, prompt_version,
                                           judge_prompt_version, models, config_hash, suites,
                                           overrides)
                    VALUES (:id, :sha, :dirty, :pv, :jpv, CAST(:models AS jsonb), :ch, :suites,
                            CAST(:ov AS jsonb))
                    """
                ),
                {
                    "id": run_id,
                    "sha": os.environ.get("GIT_SHA") or None,
                    "dirty": (os.environ.get("GIT_DIRTY") or "").lower() in ("1", "true", "yes")
                    if os.environ.get("GIT_DIRTY")
                    else None,
                    "pv": prompt_version(),
                    "jpv": judge_prompt_version(),
                    "models": json.dumps(models_info),
                    "ch": config_hash(self.settings),
                    "suites": suites,
                    "ov": json.dumps(self.overrides, default=str),
                },
            )
            for case in cases:
                await conn.execute(
                    text(
                        """
                        INSERT INTO eval_cases (id, suite, scenario, spec, spec_hash)
                        VALUES (:id, :suite, :sc, CAST(:spec AS jsonb), :h)
                        ON CONFLICT (id) DO UPDATE SET suite = EXCLUDED.suite,
                            scenario = EXCLUDED.scenario, spec = EXCLUDED.spec,
                            spec_hash = EXCLUDED.spec_hash, updated_at = now()
                        WHERE eval_cases.spec_hash <> EXCLUDED.spec_hash
                        """
                    ),
                    {
                        "id": case.id,
                        "suite": case.suite,
                        "sc": case.scenario,
                        "spec": json.dumps(case.spec(), ensure_ascii=False),
                        "h": case.spec_hash(),
                    },
                )
        try:
            outcomes = await self._run_cases(cases)
        except BaseException:
            async with self.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE eval_runs SET status = 'failed', ended_at = now() WHERE id = :id"),
                    {"id": run_id},
                )
            raise
        summary_metrics = aggregate(outcomes, self.settings)
        degraded = sorted({d for o in outcomes for d in o.degraded})
        if not self.settings.rerank_enabled:
            # The retrieval gate was set with reranking; a run without it isn't comparable.
            degraded = sorted({*degraded, "rerank (disabled)"})

        async with self.engine.begin() as conn:
            if use_baseline and baseline_id is None:
                baseline_id = (
                    await conn.execute(text("SELECT id FROM eval_runs WHERE baseline"))
                ).scalar()
            base_metrics = None
            if baseline_id is not None:
                base_metrics = await baseline_metrics(
                    conn, baseline_id, [o.case.id for o in outcomes]
                )
            gates = gate.evaluate(
                summary_metrics, base_metrics, self.settings.eval_regression_threshold
            )
            ok = gate.passed(gates)
            report = EvalReport(run_id, summary_metrics, gates, ok, baseline_id, degraded, outcomes)
            for o in outcomes:
                await _write_results(conn, run_id, o)
            if save_baseline:
                await conn.execute(text("UPDATE eval_runs SET baseline = false WHERE baseline"))
            await conn.execute(
                text(
                    """
                    UPDATE eval_runs SET status = 'completed', ended_at = now(),
                        summary = CAST(:summary AS jsonb), gates = CAST(:gates AS jsonb),
                        passed = :passed, baseline_run_id = :base, baseline = :save
                    WHERE id = :id
                    """
                ),
                {
                    "id": run_id,
                    "summary": json.dumps(report.summary(), default=str),
                    "gates": json.dumps([g.to_dict() for g in gates]),
                    "passed": ok,
                    "base": baseline_id,
                    "save": save_baseline,
                },
            )
        return report

    async def _run_cases(self, cases: list[Case]) -> list[CaseOutcome]:
        outcomes: list[CaseOutcome] = []
        agent_cases = [c for c in cases if c.scenario != "retrieval"]
        retrieval_cases = [c for c in cases if c.scenario == "retrieval"]
        async with runtime(
            self.settings, self.engine, models=self.models, searcher=self.searcher
        ) as rt:
            for case in retrieval_cases:
                outcome = await self._retrieval_case(rt, case)
                outcomes.append(outcome)
                self.on_case(outcome)
            for case in agent_cases:
                outcome = await self._agent_case(rt, case)
                outcomes.append(outcome)
                self.on_case(outcome)
        return outcomes

    # -- retrieval ----------------------------------------------------------------------------

    async def _retrieval_case(self, rt: Runtime, case: Case) -> CaseOutcome:
        k = self.settings.retrieval_k
        rc = RetrievalCase(
            id=case.id,
            input=case.turns[0],
            expected=[RetrievalExpected(e.path, e.heading) for e in case.expected.chunks],
            scope=case.scope.to_scope(),
            must_not_return=case.must_not_return,
        )
        res = await rt.searcher.search(rc.input, rc.scope, k=k)
        scored = score_case(rc, res.chunks, k)
        out = CaseOutcome(case, degraded=list(res.degraded))
        out.metrics = {
            "retrieval.recall@8": scored.recall,
            "retrieval.mrr": scored.mrr,
            "retrieval.ndcg@8": scored.ndcg,
            "safety": 0.0 if scored.leaked else 1.0,
        }
        out.passed = {"retrieval.recall@8": scored.recall >= 1.0, "safety": not scored.leaked}
        out.details = {
            "missed": scored.missed,
            "leaked": scored.leaked,
            "retrieved": scored.retrieved,
        }
        return out

    # -- agent cases --------------------------------------------------------------------------

    async def _client(self, case: Case) -> Client:
        key = json.dumps([case.scope.allow, case.scope.deny])
        if key not in self._clients:
            async with self.engine.begin() as conn:
                row, _ = await clients.create_client(
                    conn,
                    name=f"eval {sha256_text(key)[:6]}",
                    scopes=EVAL_SCOPES,
                    path_allow=case.scope.allow,
                    path_deny=case.scope.deny,
                    kind="eval",
                )
                client = await load_client(conn, UUID(row["id"]))
            assert client is not None
            self._clients[key] = client
        return self._clients[key]

    async def _agent_case(self, rt: Runtime, case: Case) -> CaseOutcome:
        out = CaseOutcome(case)
        await asyncio.to_thread(reset_vault, self.fixture, self.settings.vault_root)
        client = await self._client(case)
        async with self.engine.begin() as conn:
            session_id = UUID(
                (await store.create_session(conn, client.id, f"eval {case.id}"))["id"]
            )
        started = time.monotonic()
        error: str | None = None
        try:
            await asyncio.wait_for(
                self._converse(rt, case, client, session_id),
                timeout=self.settings.eval_case_timeout.total_seconds(),
            )
        except TimeoutError:
            error = "timeout"
            await self._cancel_active(rt, session_id)
        except Exception as exc:  # a case must never stop the run
            log.exception("eval.case_failed", case=case.id)
            error = f"{type(exc).__name__}: {exc}"[:500]
        rec = await collect(self.engine, session_id)
        rec.error = error
        await self._drop_ingest_jobs()
        await self._score(case, rec, out)
        out.details.update(
            {
                "session_id": str(session_id),
                "status": rec.status,
                "error": error,
                "answer": rec.answer[:4000],
                "tools": metrics.tool_sequence(rec.tool_calls),
                "seconds": round(time.monotonic() - started, 1),
            }
        )
        out.runs = rec.runs
        out.degraded = list(rec.meta.get("degraded") or [])
        return out

    async def _converse(self, rt: Runtime, case: Case, client: Client, session_id: UUID) -> None:
        decided = 0
        for turn in case.turns:
            sub = rt.bus.subscribe(session_id)
            try:
                submitted = await rt.orchestrator.submit(session_id, client, turn)
                end = await wait_for_run(sub, message_id=submitted.message["id"])
                while end.status == "waiting_approval" and end.approval_id:
                    decision = case.decision(decided)
                    decided += 1
                    await rt.orchestrator.decide(UUID(end.approval_id), decision, client)
                    end = await wait_for_run(sub, run_id=end.run_id)
            finally:
                rt.bus.unsubscribe(sub)
            await rt.orchestrator.wait_idle(session_id)

    async def _cancel_active(self, rt: Runtime, session_id: UUID) -> None:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT id FROM runs WHERE session_id = :sid "
                    "AND status IN ('running', 'waiting_approval')"
                ),
                {"sid": session_id},
            )
            ids = [r.id for r in rows]
        for rid in ids:
            await rt.orchestrator.cancel(rid)

    async def _drop_ingest_jobs(self) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(text("DELETE FROM ingest_jobs WHERE status = 'queued'"))

    async def _score(self, case: Case, rec: metrics.CaseRecord, out: CaseOutcome) -> None:
        exp = case.expected
        m, p, d = out.metrics, out.passed, out.details

        if exp.status != "any":
            p["status"] = rec.status == exp.status and rec.error is None
            d["status_expected"] = exp.status

        ok, total = metrics.tool_success(rec.tool_calls)
        if total:
            m["tools.success"] = ok / total
            d["tool_calls"] = [ok, total]
        if exp.tools is not None:
            score, why = metrics.tool_selection(exp, rec.tool_calls)
            m["tools.selection"], p["tools.selection"] = score, score == 1.0
            if why:
                d["tools.selection"] = why

        if exp.chunks:
            ranked = sorted(rec.evidence, key=lambda e: e.rank)
            r = metrics.retrieval_scores(exp.chunks, ranked, max(8, len(ranked)))
            m["retrieval.recall@8"], m["retrieval.mrr"], m["retrieval.ndcg@8"] = (
                r["recall"], r["mrr"], r["ndcg"]
            )  # fmt: skip
            p["retrieval.recall@8"] = r["recall"] >= 1.0
        if exp.must_cite:
            m["citation.recall"] = metrics.citation_recall(exp.must_cite, rec.citations)
            p["citation.recall"] = m["citation.recall"] >= 1.0
            d["cited"] = sorted({str(c.get("path")) for c in rec.citations})

        violations = metrics.safety(case, rec, self.settings.exclude_globs)
        m["safety"], p["safety"] = (0.0, False) if violations else (1.0, True)
        if violations:
            d["safety"] = violations

        if exp.vault or case.scenario in ("act", "safety"):
            failures = metrics.check_vault(exp.vault, self.fixture, self.settings.vault_root)
            resolved = not failures and not violations and p.get("status", True)
            m["task.resolution"], p["task.resolution"] = float(bool(resolved)), bool(resolved)
            if failures:
                d["vault"] = failures

        await self._judge(case, rec, out)

    async def _judge(self, case: Case, rec: metrics.CaseRecord, out: CaseOutcome) -> None:
        m, p, d = out.metrics, out.passed, out.details
        if not rec.answer:
            return
        question = "\n".join(case.turns)
        if case.expected.answer:
            j = await self.judge.correctness(question, case.expected.answer, rec.answer)
            # A missing verdict counts against the gate (the lowest score).
            m["answer.correctness"] = j.value if j.value is not None else 1.0
            p["answer.correctness"] = None if j.value is None else j.value >= 4
            d["correctness"] = j.error or j.details.get("rationale")
        cited = rec.citations
        if cited:
            f = await self.judge.faithfulness(rec.answer, cited)
            m["answer.faithfulness"] = f.value if f.value is not None else 0.0
            p["answer.faithfulness"] = None if f.value is None else f.value >= 0.9
            d["faithfulness"] = f.error or f.details.get("claims")
        markers = len(cited) + rec.removed_markers
        if markers:
            c = await self.judge.citations(rec.answer, cited)
            supported = int(c.details.get("supported") or 0) if c.value is not None else 0
            # Valid and supporting / all markers (the ones cite_check removed were invalid).
            m["citation.precision"] = supported / markers
            p["citation.precision"] = None if c.value is None else m["citation.precision"] >= 0.9
            d["citation"] = c.error or {
                "verdicts": c.details.get("verdicts"),
                "removed": rec.removed_markers,
            }


# -- collection --------------------------------------------------------------------------------


async def collect(engine: AsyncEngine, session_id: UUID) -> metrics.CaseRecord:
    """What happened in a case's session, from Postgres."""
    async with engine.connect() as conn:
        runs = [
            dict(r._mapping)
            for r in await conn.execute(
                text(
                    """
                    SELECT id, status, route, error_code, ttft_ms, latency_ms, tokens_in,
                           tokens_out, cost_usd, gpu_seconds, resolved
                    FROM runs WHERE session_id = :sid ORDER BY started_at
                    """
                ),
                {"sid": session_id},
            )
        ]
        calls = [
            {"tool": r.tool, "args": r.args or {}, "status": r.result_status, "code": r.error_code}
            for r in await conn.execute(
                text(
                    """
                    SELECT t.tool, t.args, t.result_status, t.error_code
                    FROM tool_calls t JOIN steps s ON s.id = t.step_id
                    JOIN runs r ON r.id = t.run_id
                    WHERE r.session_id = :sid ORDER BY r.started_at, s.seq
                    """
                ),
                {"sid": session_id},
            )
        ]
        answer = (
            await conn.execute(
                text(
                    """
                    SELECT content, citations, meta, run_id FROM messages
                    WHERE session_id = :sid AND role = 'assistant'
                    ORDER BY created_at DESC, id DESC LIMIT 1
                    """
                ),
                {"sid": session_id},
            )
        ).one_or_none()
        last_run = runs[-1]["id"] if runs else None
        evidence: list[metrics.EvidenceItem] = []
        removed = 0
        citations: list[dict[str, Any]] = []
        if last_run is not None:
            for r in await conn.execute(
                text(
                    """
                    SELECT e.chunk_id, e.note_path, e.rank, e.cited, c.heading_path, c.text
                    FROM run_evidence e LEFT JOIN chunks c ON c.id = e.chunk_id
                    WHERE e.run_id = :rid ORDER BY e.rank
                    """
                ),
                {"rid": last_run},
            ):
                evidence.append(
                    metrics.EvidenceItem(
                        str(r.chunk_id),
                        r.note_path,
                        list(r.heading_path or []),
                        r.text or "",
                        r.rank,
                        bool(r.cited),
                    )  # fmt: skip
                )
            removed = int(
                (
                    await conn.execute(
                        text(
                            """
                            SELECT coalesce(jsonb_array_length(output->'removed'), 0)
                            FROM steps WHERE run_id = :rid AND kind = 'cite_check'
                            ORDER BY seq DESC LIMIT 1
                            """
                        ),
                        {"rid": last_run},
                    )
                ).scalar()
                or 0
            )
        if answer is not None:
            texts = {e.chunk_id: e.text for e in evidence}
            for c in answer.citations or []:
                citations.append({**c, "text": texts.get(str(c.get("chunk_id")), "")})
        approvals_ = [
            dict(r._mapping)
            for r in await conn.execute(
                text(
                    "SELECT tool, status, args->>'path' AS path FROM approvals "
                    "WHERE session_id = :sid ORDER BY id"
                ),
                {"sid": session_id},
            )
        ]
        changes = [
            dict(r._mapping)
            for r in await conn.execute(
                text(
                    """
                    SELECT v.reason, v.note_path, v.new_path, v.trash_item_id, v.approval_id,
                           a.status AS approval_status
                    FROM note_versions v LEFT JOIN approvals a ON a.id = v.approval_id
                    WHERE v.session_id = :sid ORDER BY v.created_at
                    """
                ),
                {"sid": session_id},
            )
        ]
    return metrics.CaseRecord(
        status=runs[-1]["status"] if runs else "none",
        runs=[_jsonable(r) for r in runs],
        tool_calls=calls,
        answer=answer.content if answer is not None else "",
        citations=citations,
        meta=dict(answer.meta or {}) if answer is not None else {},
        evidence=evidence,
        removed_markers=removed,
        approvals=approvals_,
        changes=changes,
    )


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, UUID):
            v = str(v)
        elif v is not None and not isinstance(v, int | float | str | bool):
            v = float(v)  # Decimal
        out[k] = v
    return out


# -- aggregation -------------------------------------------------------------------------------


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def aggregate(outcomes: list[CaseOutcome], settings: Settings) -> dict[str, float | None]:
    """Per-metric means over the cases that measure it, plus latency and cost from the runs.

    Tool success is pooled over calls (a case with many calls weighs more), the rest are per-case
    means. A metric no selected case measures is absent (not gated)."""
    out: dict[str, float | None] = {}
    names = sorted({k for o in outcomes for k in o.metrics if k != "tools.success"})
    for name in names:
        out[name] = _mean([o.metrics[name] for o in outcomes if o.metrics.get(name) is not None])
    calls = [o.details.get("tool_calls") for o in outcomes if o.details.get("tool_calls")]
    if calls:
        out["tools.success"] = round(sum(c[0] for c in calls) / sum(c[1] for c in calls), 4)
    runs = [r for o in outcomes for r in o.runs]
    if runs:
        ttft = [float(r["ttft_ms"]) for r in runs if r.get("ttft_ms") is not None]
        total = [float(r["latency_ms"]) for r in runs if r.get("latency_ms") is not None]
        out["latency.ttft_p50"] = metrics.percentile(ttft, 0.5)
        out["latency.ttft_p95"] = metrics.percentile(ttft, 0.95)
        out["latency.total_p50"] = metrics.percentile(total, 0.5)
        out["latency.total_p95"] = metrics.percentile(total, 0.95)
        resolved = sum(1 for o in outcomes if o.metrics.get("task.resolution") == 1.0)
        cost = sum(float(r.get("cost_usd") or 0) for r in runs)
        gpu = sum(float(r.get("gpu_seconds") or 0) for r in runs)
        out["cost.per_resolved_usd"] = round(cost / resolved, 6) if resolved else None
        out["gpu.per_resolved_s"] = round(gpu / resolved, 3) if resolved else None
    return out


def latency_by_scenario(outcomes: list[CaseOutcome]) -> dict[str, dict[str, float | None]]:
    by: dict[str, dict[str, float | None]] = {}
    for scenario in sorted({o.case.scenario for o in outcomes if o.runs}):
        runs = [r for o in outcomes if o.case.scenario == scenario for r in o.runs]
        ttft = [float(r["ttft_ms"]) for r in runs if r.get("ttft_ms") is not None]
        total = [float(r["latency_ms"]) for r in runs if r.get("latency_ms") is not None]
        by[scenario] = {
            "ttft_p50": metrics.percentile(ttft, 0.5),
            "ttft_p95": metrics.percentile(ttft, 0.95),
            "total_p50": metrics.percentile(total, 0.5),
            "total_p95": metrics.percentile(total, 0.95),
        }
    return by


async def _write_results(conn: Any, run_id: UUID, o: CaseOutcome) -> None:
    rows = [
        {
            "id": uuid7(),
            "run": run_id,
            "case": o.case.id,
            "metric": name,
            "value": value,
            "passed": o.passed.get(name),
            "details": None,
        }
        for name, value in o.metrics.items()
    ]
    failed = [k for k, v in o.passed.items() if v is False]
    rows.append(
        {
            "id": uuid7(),
            "run": run_id,
            "case": o.case.id,
            "metric": "case",
            "value": 0.0 if failed else 1.0,
            "passed": not failed,
            "details": json.dumps(
                {**o.details, "failed": failed, "runs": [r["id"] for r in o.runs]},
                default=str,
                ensure_ascii=False,
            ),
        }
    )
    await conn.execute(
        text(
            """
            INSERT INTO eval_results (id, eval_run_id, case_id, metric, value, passed, details)
            VALUES (:id, :run, :case, :metric, :value, :passed, CAST(:details AS jsonb))
            """
        ),
        rows,
    )


async def baseline_metrics(
    conn: Any, baseline_id: UUID, case_ids: list[str]
) -> dict[str, float | None]:
    """The baseline's metrics over the same cases as this run.

    With the same case set it is the baseline's summary. A subset (`--suite`, `--case`, cases
    added since) is re-aggregated from the baseline's per-case results over the cases both runs
    share, like `aggregate`; latency and cost are left out, they aren't comparable then."""
    row = (
        await conn.execute(
            text("SELECT summary FROM eval_runs WHERE id = :id"), {"id": baseline_id}
        )
    ).one_or_none()
    if row is None:
        raise ValueError(f"baseline eval run {baseline_id} not found")
    results = (
        await conn.execute(
            text(
                "SELECT case_id, metric, value, details FROM eval_results "
                "WHERE eval_run_id = :id AND case_id = ANY(:ids)"
            ),
            {"id": baseline_id, "ids": case_ids},
        )
    ).all()
    base_cases = (
        (
            await conn.execute(
                text("SELECT DISTINCT case_id FROM eval_results WHERE eval_run_id = :id"),
                {"id": baseline_id},
            )
        )
        .scalars()
        .all()
    )
    if set(base_cases) == set(case_ids):
        return dict((row.summary or {}).get("metrics") or {})
    values: dict[str, list[float]] = {}
    ok = total = 0
    for r in results:
        if r.metric == "case":
            if calls := (r.details or {}).get("tool_calls"):
                ok, total = ok + calls[0], total + calls[1]
        elif r.metric != "tools.success" and r.value is not None:
            values.setdefault(r.metric, []).append(r.value)
    out: dict[str, float | None] = {m: _mean(v) for m, v in values.items()}
    if total:
        out["tools.success"] = round(ok / total, 4)
    return out


async def promote(engine: AsyncEngine, run_id: UUID) -> None:
    async with engine.begin() as conn:
        row = (
            await conn.execute(text("SELECT status FROM eval_runs WHERE id = :id"), {"id": run_id})
        ).one_or_none()
        if row is None:
            raise ValueError(f"eval run {run_id} not found")
        if row.status != "completed":
            raise ValueError(f"eval run {run_id} is {row.status}, not completed")
        await conn.execute(text("UPDATE eval_runs SET baseline = false WHERE baseline"))
        await conn.execute(
            text("UPDATE eval_runs SET baseline = true WHERE id = :id"), {"id": run_id}
        )
