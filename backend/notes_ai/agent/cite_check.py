"""Deterministic citation validation (§2.7).

The model cites evidence items as `[n]` (or `[1, 3]`). A marker is valid only if `n` numbers an
item of this run's evidence. Invalid numbers are removed, and an answer whose markers were all
invalid is flagged `citation_repaired`. Markdown links (`[1](url)`) and footnotes (`[^1]`) are
not markers. gpt-oss was trained to cite as `【1】` / `【1†L4-L9】`; those are normalized to `[1]`
first, so a correct citation in the model's native style doesn't cost a regeneration.
"""

import re
from dataclasses import dataclass, field
from typing import Any

NATIVE_MARKER_RE = re.compile(r"【\s*(\d{1,3})(?:\s*†[^】]*)?\s*】")
MARKER_RE = re.compile(r"\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\](?!\()")
NOT_FOUND_RE = re.compile(
    r"couldn['’]?t find|could not find|can['’]?t find|cannot find|did(?: not|n['’]?t) find|"
    r"no notes|nothing (?:in|about)|don['’]?t (?:have|see) any notes|"
    r"не наш(?:ёл|ел|ла)|нет заметок",
    re.IGNORECASE,
)


@dataclass
class CiteResult:
    answer: str
    cited: list[int] = field(default_factory=list)  # valid evidence numbers, first-use order
    removed: list[int] = field(default_factory=list)

    @property
    def repaired(self) -> bool:
        return bool(self.removed)


def check(answer: str, evidence_count: int) -> CiteResult:
    """Keep markers that number an evidence item (1..evidence_count); drop the rest."""
    answer = normalize_markers(answer)
    result = CiteResult(answer)

    def replace(m: re.Match[str]) -> str:
        kept: list[int] = []
        for part in m.group(1).split(","):
            n = int(part)
            if 1 <= n <= evidence_count:
                if n not in kept:
                    kept.append(n)
                if n not in result.cited:
                    result.cited.append(n)
            else:
                result.removed.append(n)
        return "".join(f"[{n}]" for n in kept)

    cleaned = MARKER_RE.sub(replace, answer)
    if result.removed:
        # Tidy what an emptied marker leaves behind: "idea [9]." → "idea."
        cleaned = re.sub(r"[ \t]+([.,;:!?)])", r"\1", cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = re.sub(r"[ \t]+$", "", cleaned, flags=re.MULTILINE)
    result.answer = cleaned
    return result


def normalize_markers(answer: str) -> str:
    return NATIVE_MARKER_RE.sub(r"[\1]", answer)


def is_not_found(answer: str) -> bool:
    return bool(NOT_FOUND_RE.search(answer))


def needs_regeneration(route: str, evidence_count: int, result: CiteResult) -> bool:
    """A retrieval answer that has evidence but cites none of it, and doesn't say "not found"."""
    return (
        route == "retrieve"
        and evidence_count > 0
        and not result.cited
        and not is_not_found(result.answer)
    )


def citations(result: CiteResult, evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The stored citation list: one entry per cited evidence number, with its line range."""
    out = []
    for n in sorted(result.cited):
        ev = evidence[n - 1]
        out.append(
            {
                "n": n,
                "chunk_id": ev["chunk_id"],
                "note_id": ev["note_id"],
                "path": ev["path"],
                "title": ev["title"],
                "heading_path": ev["heading_path"],
                "line_start": ev["line_start"],
                "line_end": ev["line_end"],
                "chunk_hash": ev["chunk_hash"],
            }
        )
    return out
