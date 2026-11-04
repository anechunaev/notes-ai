from decimal import Decimal

from notes_ai.core.config import REPO_ROOT
from notes_ai.obs import costs
from notes_ai.orchestrator.recorder import Step


def test_cost_per_million_tokens_and_unknown_models_are_free(tmp_path):
    prices = tmp_path / "prices.yaml"
    prices.write_text('models:\n  "cloud:big": { input: 3.0, output: 15.0 }\n')
    table = costs.load_prices.__wrapped__(prices)
    assert costs.cost("cloud:big", 1_000_000, 100_000, table) == Decimal("4.5")
    assert costs.cost("ollama:other", 10, 10, table) == 0
    assert costs.cost(None, 10, 10, table) == 0
    assert costs.cost("cloud:big", None, None, table) == 0
    assert costs.load_prices.__wrapped__(tmp_path / "missing.yaml") == {}


def test_repo_price_table_loads():
    table = costs.load_prices.__wrapped__(REPO_ROOT / "config" / "prices.yaml")
    assert table["ollama:gpt-oss:20b"] == (Decimal(0), Decimal(0))


def test_step_usage_adds_tokens_and_ollama_gpu_seconds():
    step = Step("llm", "respond")
    step.add_usage({"input_tokens": 10, "output_tokens": 2})
    step.add_usage(None, {"model": "x"})  # a non-final chunk: no durations
    step.add_usage(
        {"input_tokens": 5, "output_tokens": 1},
        {"eval_duration": 1_000_000_000, "prompt_eval_duration": 250_000_000},
    )
    assert (step.tokens_in, step.tokens_out, step.gpu_seconds) == (15, 3, 1.25)
    step.mark_first_token()
    first = step.ttft_ms
    step.mark_first_token()
    assert first is not None and step.ttft_ms == first
