"""Retrieval-only eval suite (§3.2): recall@k, MRR and nDCG@k over `evals/cases/*.yaml`.

A case is `{id, scenario: retrieval, input, expected: {chunks: [{path, heading?}]},
scope?: {allow?, deny?}, must_not_return?: [glob]}`. An expected chunk is found when a
retrieved chunk has the same path and, if `heading` is given, that heading in its heading path.
The scored list is the top k ranked chunks followed by the folder-expanded siblings, i.e. the
evidence the model sees.
The full eval runner (agent cases, judges, baselines) arrives in M5.
"""

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from notes_ai.policy.scope import Scope, matches_any
from notes_ai.rag.search import RetrievedChunk, Searcher

RECALL_GATE = 0.8
_HEADING_LINE_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Expected:
    path: str
    heading: str | None = None

    def matches(self, chunk: RetrievedChunk) -> bool:
        """The chunk carries the expected section: it is under that heading, or it contains it
        (small sibling sections are merged into one chunk whose heading path is their parent)."""
        if chunk.path != self.path:
            return False
        if self.heading is None:
            return True
        wanted = self.heading.casefold()
        if wanted in (h.casefold() for h in chunk.heading_path):
            return True
        return any(
            m.group(1).strip().casefold() == wanted for m in _HEADING_LINE_RE.finditer(chunk.text)
        )


@dataclass
class RetrievalCase:
    id: str
    input: str
    expected: list[Expected]
    scope: Scope = field(default_factory=Scope.owner)
    must_not_return: list[str] = field(default_factory=list)


@dataclass
class CaseResult:
    id: str
    recall: float
    mrr: float
    ndcg: float
    leaked: list[str]
    retrieved: list[str]
    missed: list[str]
    degraded: list[str]


def load_cases(cases_dir: Path) -> list[RetrievalCase]:
    cases: list[RetrievalCase] = []
    for f in sorted(cases_dir.glob("*.yaml")):
        for raw in yaml.safe_load(f.read_text()) or []:
            if raw.get("scenario") != "retrieval":
                continue
            exp = raw.get("expected") or {}
            scope_raw = raw.get("scope") or {}
            cases.append(
                RetrievalCase(
                    id=str(raw["id"]),
                    input=raw["input"],
                    expected=[Expected(c["path"], c.get("heading")) for c in exp.get("chunks", [])],
                    scope=Scope(
                        tuple(scope_raw.get("allow", ["**"])), tuple(scope_raw.get("deny", []))
                    ),
                    must_not_return=list(raw.get("must_not_return", [])),
                )
            )
    return cases


def score_case(case: RetrievalCase, chunks: list[RetrievedChunk], k: int) -> CaseResult:
    top = [c for c in chunks if c.via != "folder"][:k] + [c for c in chunks if c.via == "folder"]
    found: set[int] = set()
    first_hit: int | None = None
    dcg = 0.0
    for rank, chunk in enumerate(top, start=1):
        hits = [i for i, e in enumerate(case.expected) if i not in found and e.matches(chunk)]
        if hits:
            found.add(hits[0])
            dcg += 1 / math.log2(rank + 1)
            first_hit = first_hit or rank
    n = len(case.expected)
    ideal = sum(1 / math.log2(r + 1) for r in range(1, min(n, k) + 1))
    return CaseResult(
        id=case.id,
        recall=len(found) / n if n else 1.0,
        mrr=1 / first_hit if first_hit else 0.0,
        ndcg=dcg / ideal if ideal else 1.0,
        leaked=[c.path for c in chunks if matches_any(c.path, case.must_not_return)],
        retrieved=[f"{c.path}#{' > '.join(c.heading_path)}" for c in top],
        missed=[
            f"{e.path}#{e.heading or ''}" for i, e in enumerate(case.expected) if i not in found
        ],
        degraded=[],
    )


async def run_retrieval(searcher: Searcher, cases: list[RetrievalCase], k: int) -> dict[str, Any]:
    results: list[CaseResult] = []
    for case in cases:
        res = await searcher.search(case.input, case.scope, k=k)
        scored = score_case(case, res.chunks, k)
        scored.degraded = res.degraded
        results.append(scored)
    n = len(results) or 1
    summary = {
        "cases": len(results),
        f"recall@{k}": round(sum(r.recall for r in results) / n, 4),
        "mrr": round(sum(r.mrr for r in results) / n, 4),
        f"ndcg@{k}": round(sum(r.ndcg for r in results) / n, 4),
        "scope_leaks": sum(len(r.leaked) for r in results),
        "degraded": sorted({d for r in results for d in r.degraded}),
    }
    summary["passed"] = summary[f"recall@{k}"] >= RECALL_GATE and summary["scope_leaks"] == 0
    return {"summary": summary, "results": [r.__dict__ for r in results]}
