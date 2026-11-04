"""Versioned prompt files (§2.7). `PROMPT_VERSION` is recorded on every run."""

from functools import cache
from pathlib import Path

from notes_ai.core.hashing import sha256_text

PROMPTS_DIR = Path(__file__).parent / "prompts"
SERIES = "v1"


@cache
def prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


@cache
def prompt_version() -> str:
    """`v1-<sha8>`: the series plus a hash of every prompt file, so any edit is visible."""
    parts = [f"{p.name}\n{p.read_text(encoding='utf-8')}" for p in sorted(PROMPTS_DIR.glob("*.md"))]
    return f"{SERIES}-{sha256_text(''.join(parts))[:8]}"
