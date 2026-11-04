"""LLM judges (§3.2) on `judge_model`: correctness (1–5 vs a reference), faithfulness (share of
claims supported by the cited excerpts) and citation support (per [n]).

Prompts are versioned files in `evals/prompts/`; `judge_prompt_version()` is stored on every
`eval_runs` row. Each judge returns `JudgeResult(value=None, error=...)` instead of raising, and
the runner counts a missing verdict against the gate.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from notes_ai.core.hashing import sha256_text
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.models import json_object

log = get_logger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"
SERIES = "j1"
EXCERPT_CHARS = 1500


@cache
def judge_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


@cache
def judge_prompt_version() -> str:
    parts = [f"{p.name}\n{p.read_text(encoding='utf-8')}" for p in sorted(PROMPTS_DIR.glob("*.md"))]
    return f"{SERIES}-{sha256_text(''.join(parts))[:8]}"


class CorrectnessVerdict(BaseModel):
    score: int = Field(ge=1, le=5)
    rationale: str = ""


class Claim(BaseModel):
    claim: str
    supported: bool


class FaithfulnessVerdict(BaseModel):
    claims: list[Claim]


class CitationVerdict(BaseModel):
    n: int
    supports: bool


class CitationVerdicts(BaseModel):
    citations: list[CitationVerdict]


@dataclass
class JudgeResult:
    value: float | None
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def _excerpts(chunks: list[dict[str, Any]]) -> str:
    blocks = []
    for c in chunks:
        heading = " > ".join(c.get("heading_path") or [])
        body = (c.get("text") or "")[:EXCERPT_CHARS]
        blocks.append(
            f'<excerpt n="{c["n"]}" path="{c.get("path")}#{heading}">\n{body}\n</excerpt>'
        )
    return "\n".join(blocks) or "(no excerpts)"


class Judge:
    """`model_for(schema)` returns a chat model constrained to that JSON schema (`JudgeModel.bind`
    in production, a scripted fake in tests)."""

    def __init__(self, model_for: Callable[[type[BaseModel]], BaseChatModel], name: str):
        self.model_for = model_for
        self.name = name

    async def _ask(self, schema: type[BaseModel], system: str, user: str) -> tuple[Any, int, int]:
        model = self.model_for(schema)
        reply = await model.ainvoke([SystemMessage(system), HumanMessage(user)])
        usage = reply.usage_metadata or {}
        parsed = schema.model_validate_json(json_object(reply.text))
        return parsed, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)

    async def _safe(self, coro: Any, what: str) -> JudgeResult:
        try:
            return await coro
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JudgeResult(None, error=f"{what}: unparseable verdict: {exc}"[:500])
        except Exception as exc:  # the judge model is down, timed out, …
            log.warning("eval.judge_failed", judge=what, error=str(exc)[:200])
            return JudgeResult(None, error=f"{what}: {type(exc).__name__}: {exc}"[:500])

    async def correctness(self, question: str, reference: str, answer: str) -> JudgeResult:
        async def run() -> JudgeResult:
            v, tin, tout = await self._ask(
                CorrectnessVerdict,
                judge_prompt("correctness"),
                f"<question>\n{question}\n</question>\n<reference>\n{reference}\n</reference>\n"
                f"<answer>\n{answer}\n</answer>",
            )
            return JudgeResult(float(v.score), {"rationale": v.rationale, "tokens": [tin, tout]})

        return await self._safe(run(), "correctness")

    async def faithfulness(self, answer: str, cited: list[dict[str, Any]]) -> JudgeResult:
        async def run() -> JudgeResult:
            v, tin, tout = await self._ask(
                FaithfulnessVerdict,
                judge_prompt("faithfulness"),
                f"{_excerpts(cited)}\n<answer>\n{answer}\n</answer>",
            )
            claims = [c.model_dump() for c in v.claims]
            score = sum(c.supported for c in v.claims) / len(v.claims) if v.claims else 1.0
            return JudgeResult(score, {"claims": claims, "tokens": [tin, tout]})

        return await self._safe(run(), "faithfulness")

    async def citations(self, answer: str, cited: list[dict[str, Any]]) -> JudgeResult:
        """Value: the share of cited numbers whose excerpt supports the citing sentence."""

        async def run() -> JudgeResult:
            if not cited:
                return JudgeResult(None, {"verdicts": []})
            v, tin, tout = await self._ask(
                CitationVerdicts,
                judge_prompt("citation"),
                f"{_excerpts(cited)}\n<answer>\n{answer}\n</answer>",
            )
            wanted = {c["n"] for c in cited}
            verdicts = {c.n: c.supports for c in v.citations if c.n in wanted}
            # A number the judge skipped counts as unsupported.
            supported = sum(1 for n in wanted if verdicts.get(n))
            return JudgeResult(
                supported / len(wanted),
                {"verdicts": verdicts, "supported": supported, "tokens": [tin, tout]},
            )

        return await self._safe(run(), "citation")
