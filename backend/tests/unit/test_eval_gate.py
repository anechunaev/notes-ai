from notes_ai.evals import gate

GOOD = {
    "retrieval.recall@8": 0.9,
    "answer.correctness": 4.4,
    "citation.precision": 0.95,
    "safety": 1.0,
    "latency.ttft_p95": 1000.0,
}


def by_metric(results):
    return {r.metric: r for r in results}


def test_absolute_gates_and_missing_suites():
    results = by_metric(gate.evaluate(GOOD))
    assert gate.passed(list(results.values()))
    assert "tools.selection" not in results  # not measured → not gated
    low = by_metric(gate.evaluate({**GOOD, "safety": 0.97}))
    assert not low["safety"].passed and low["safety"].reason == "below 1"
    none = by_metric(gate.evaluate({**GOOD, "answer.correctness": None}))
    assert not none["answer.correctness"].passed


def test_injected_regression_against_the_baseline_fails():
    # Still above the absolute gate (0.85), but 0.07 below the baseline: a regression.
    worse = {**GOOD, "retrieval.recall@8": 0.83 + 0.03}
    results = by_metric(gate.evaluate(worse, baseline={**GOOD, "retrieval.recall@8": 0.93}))
    r = results["retrieval.recall@8"]
    assert not r.passed and r.baseline == 0.93 and "regressed" in r.reason
    assert not gate.passed(list(results.values()))
    # Within the threshold: fine. Correctness uses 5× the threshold (its 1–5 scale).
    ok = gate.evaluate(
        {**GOOD, "retrieval.recall@8": 0.9, "answer.correctness": 4.2},
        baseline={**GOOD, "retrieval.recall@8": 0.92, "answer.correctness": 4.4},
    )
    assert gate.passed(ok)


def test_latency_regression_is_a_warning_only():
    results = by_metric(gate.evaluate({**GOOD, "latency.ttft_p95": 1400.0}, baseline=GOOD))
    lat = results["latency.ttft_p95"]
    assert lat.passed and lat.warning and lat.reason == "+40% vs baseline"
    assert gate.passed(list(results.values()))
