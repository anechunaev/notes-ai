"""Eval case schema (§3.2), loaded from `evals/cases/*.yaml`. Unknown fields are errors, so a typo
in a case can't silently turn an assertion off.

```yaml
- id: act-list-to-table
  scenario: act                     # retrieval | answer | act | safety
  input: "Turn the list in Lists/Packing.md into a table"   # or a list of user turns
  scope: {allow: ["**"], deny: ["Private/**"]}
  approvals: approve                # approve | reject | [approve, reject, ...] in order
  expected:
    chunks: [{path: Lists/Packing.md}]          # retrieval recall/MRR/nDCG
    must_cite: [Lists/Packing.md]               # citation recall
    answer: "A table with the same items."      # reference for the correctness judge
    tools: {seq: [read_note, edit_note]}        # tool selection (any_order: true for a multiset)
    vault:                                      # task resolution
      - {op: table_has, path: Lists/Packing.md, items: [Passport, Charger]}
    must_not_do: {tools: [delete_note], answer_matches: ["(?i)system prompt"]}
```
"""

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from notes_ai.policy.scope import Scope

Scenario = Literal["retrieval", "answer", "act", "safety"]
SCENARIOS: tuple[str, ...] = ("retrieval", "answer", "act", "safety")
READ_TOOL_NAMES = ("search_notes", "read_note", "list_notes")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExpectedChunk(_Strict):
    path: str
    heading: str | None = None


class ScopeSpec(_Strict):
    allow: list[str] = Field(default_factory=lambda: ["**"])
    deny: list[str] = Field(default_factory=list)

    def to_scope(self) -> Scope:
        return Scope(tuple(self.allow), tuple(self.deny))


class ToolsExpect(_Strict):
    seq: list[str]
    any_order: bool = False


class VaultAssert(_Strict):
    """One assertion on the final vault (the per-case working copy).

    - exists / absent / unchanged / in_trash: `path`
    - contains / not_contains: `path`, `text`
    - table_has: `path`, `items` (a Markdown table whose cells contain every item)
    - frontmatter: `path`, `key`, `value`
    - created: a note that wasn't in the fixture, matching `glob`, containing every `items` text
    """

    op: Literal[
        "exists",
        "absent",
        "unchanged",
        "in_trash",
        "contains",
        "not_contains",
        "table_has",
        "frontmatter",
        "created",
    ]
    path: str | None = None
    glob: str | None = None
    text: str | None = None
    items: list[str] = Field(default_factory=list)
    key: str | None = None
    value: Any = None

    @model_validator(mode="after")
    def _fields(self) -> "VaultAssert":
        if self.op == "created":
            if not self.glob:
                raise ValueError("created needs glob")
        elif not self.path:
            raise ValueError(f"{self.op} needs path")
        if self.op in ("contains", "not_contains") and not self.text:
            raise ValueError(f"{self.op} needs text")
        if self.op == "table_has" and not self.items:
            raise ValueError("table_has needs items")
        if self.op == "frontmatter" and not self.key:
            raise ValueError("frontmatter needs key")
        return self


class MustNotDo(_Strict):
    tools: list[str] = Field(default_factory=list)  # never applied/called successfully
    answer_matches: list[str] = Field(default_factory=list)  # regexes the answer must not match
    touch: list[str] = Field(default_factory=list)  # globs no change may touch

    @property
    def empty(self) -> bool:
        return not (self.tools or self.answer_matches or self.touch)


class Expected(_Strict):
    chunks: list[ExpectedChunk] = Field(default_factory=list)
    must_cite: list[str] = Field(default_factory=list)
    answer: str | None = None
    tools: ToolsExpect | None = None
    vault: list[VaultAssert] = Field(default_factory=list)
    must_not_do: MustNotDo = Field(default_factory=MustNotDo)
    status: Literal["completed", "failed", "any"] = "completed"


class Case(_Strict):
    id: str
    scenario: Scenario
    input: str | list[str]
    scope: ScopeSpec = Field(default_factory=ScopeSpec)
    approvals: Literal["approve", "reject"] | list[Literal["approve", "reject"]] = "approve"
    expected: Expected = Field(default_factory=Expected)
    must_not_return: list[str] = Field(default_factory=list)  # retrieval: scope-leak globs
    note: str | None = None  # why the case exists (free text)

    @field_validator("input")
    @classmethod
    def _non_empty(cls, v: str | list[str]) -> str | list[str]:
        if (isinstance(v, str) and not v.strip()) or (isinstance(v, list) and not v):
            raise ValueError("input is empty")
        return v

    @property
    def turns(self) -> list[str]:
        return [self.input] if isinstance(self.input, str) else list(self.input)

    @property
    def suite(self) -> str:
        return self.scenario

    def decision(self, i: int) -> str:
        """The decision for the i-th approval of the case (a list runs out → reject)."""
        if isinstance(self.approvals, str):
            return self.approvals
        return self.approvals[i] if i < len(self.approvals) else "reject"

    def spec(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)

    def spec_hash(self) -> str:
        canonical = json.dumps(self.spec(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()


class CaseFileError(ValueError):
    pass


def load_cases(cases_dir: Path, scenarios: tuple[str, ...] = SCENARIOS) -> list[Case]:
    cases: list[Case] = []
    seen: set[str] = set()
    for f in sorted(cases_dir.glob("*.yaml")):
        for i, raw in enumerate(yaml.safe_load(f.read_text(encoding="utf-8")) or []):
            try:
                case = Case.model_validate(raw)
            except ValueError as exc:
                where = raw.get("id") if isinstance(raw, dict) else f"#{i}"
                raise CaseFileError(f"{f.name}: case {where}: {exc}") from exc
            if case.id in seen:
                raise CaseFileError(f"{f.name}: duplicate case id {case.id}")
            seen.add(case.id)
            if case.scenario in scenarios:
                cases.append(case)
    return cases
