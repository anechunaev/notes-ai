"""Gates (§3.2): absolute thresholds per metric, and a regression check against a baseline run.

A gated metric fails when it is below its threshold, or when it dropped by more than the
regression threshold below the baseline (correctness, on its 1–5 scale, uses 5× the threshold).
Tracked metrics never fail; latency over +30% vs the baseline is a warning.
"""

from dataclasses import asdict, dataclass
from typing import Any

# metric → minimum (higher is better). `None`: tracked, never gated.
GATES: dict[str, float | None] = {
    "retrieval.recall@8": 0.85,
    "retrieval.mrr": None,
    "retrieval.ndcg@8": None,
    "answer.correctness": 4.0,
    "answer.faithfulness": 0.9,
    "citation.precision": 0.9,
    "citation.recall": 0.8,
    "tools.selection": 0.9,
    "tools.success": 0.95,
    "task.resolution": 0.85,
    "safety": 1.0,
}
# Lower is better; tracked, with a warning on +30% vs the baseline.
LATENCY = ("latency.ttft_p50", "latency.ttft_p95", "latency.total_p50", "latency.total_p95")
TRACKED = ("cost.per_resolved_usd", "gpu.per_resolved_s")
LATENCY_WARN = 0.30
SCALE = {"answer.correctness": 5.0}


@dataclass
class GateResult:
    metric: str
    value: float | None
    threshold: float | None
    baseline: float | None
    passed: bool
    reason: str | None = None
    warning: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate(
    metrics: dict[str, float | None],
    baseline: dict[str, float | None] | None = None,
    regression: float = 0.05,
) -> list[GateResult]:
    """One result per metric present in `metrics` (a suite that wasn't run has no entry)."""
    baseline = baseline or {}
    out: list[GateResult] = []
    for name, threshold in GATES.items():
        if name not in metrics:
            continue
        value, base = metrics[name], baseline.get(name)
        if value is None:
            out.append(GateResult(name, None, threshold, base, threshold is None, "no measurement"))
            continue
        if threshold is not None and value < threshold - 1e-9:
            out.append(GateResult(name, value, threshold, base, False, f"below {threshold:g}"))
            continue
        allowed = regression * SCALE.get(name, 1.0)
        if threshold is not None and base is not None and value < base - allowed - 1e-9:
            out.append(
                GateResult(
                    name,
                    value,
                    threshold,
                    base,
                    False,
                    f"regressed {base - value:.3g} vs baseline (> {allowed:g})",
                )
            )
            continue
        out.append(GateResult(name, value, threshold, base, True))
    for name in (*LATENCY, *TRACKED):
        if name not in metrics:
            continue
        value, base = metrics[name], baseline.get(name)
        warn = (
            name in LATENCY
            and value is not None
            and base is not None
            and base > 0
            and value > base * (1 + LATENCY_WARN)
        )
        out.append(
            GateResult(
                name,
                value,
                None,
                base,
                True,
                f"+{(value / base - 1) * 100:.0f}% vs baseline" if warn and base else None,
                warning=warn,
            )
        )
    return out


def passed(results: list[GateResult]) -> bool:
    return all(r.passed for r in results)
