"""Shared fixtures for tests against a real Postgres (set TEST_DATABASE_URL to a scratch DB)."""

import hashlib
import math
import os
import re
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from notes_ai.core.config import Settings, get_settings
from notes_ai.core.db import dispose_engine, get_engine
from notes_ai.health import BACKEND_DIR
from notes_ai.orchestrator.runtime import setup_checkpointer

URL = os.environ.get("TEST_DATABASE_URL")
INDEX_TABLES = "notes, chunks, note_links, note_tags, folders, ingest_jobs, service_state"
CHAT_TABLES = (
    "sessions, messages, session_events, runs, steps, tool_calls, run_evidence, clients, owner, "
    "web_sessions, checkpoints, checkpoint_blobs, checkpoint_writes, approvals, note_versions, "
    "trash_items, feedback, user_prefs"
)
EVAL_TABLES = "eval_cases, eval_runs, eval_results"
# audit_log is append-only (its trigger blocks TRUNCATE): tests filter it by session or run.
DIM = 1024


def word_count(text_: str) -> int:
    return len(text_.split())


class FakeEmbedder:
    """Deterministic bag-of-words vectors: texts sharing words are close. Counts embedded texts."""

    model = "fake-bow"

    def __init__(self) -> None:
        self.calls = 0
        self.texts = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        self.texts += len(texts)
        return [bow_vector(t) for t in texts]


def bow_vector(text_: str) -> list[float]:
    vec = [0.0] * DIM
    for word in re.findall(r"\w+", text_.lower()):
        h = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
        vec[h % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    vec[0] += 1e-6  # never an all-zero vector (cosine distance would be NaN)
    return [v / norm for v in vec]


@pytest.fixture
async def engine(monkeypatch):
    if not URL:
        pytest.skip("TEST_DATABASE_URL not set")
    monkeypatch.setenv("DATABASE_URL", URL)
    get_settings.cache_clear()
    await dispose_engine()
    cfg = Config(BACKEND_DIR / "alembic.ini")
    cfg.set_main_option("sqlalchemy.url", URL.replace("postgresql://", "postgresql+psycopg://", 1))
    command.upgrade(cfg, "head")
    await setup_checkpointer(get_settings())
    eng = get_engine()
    async with eng.begin() as conn:
        await conn.execute(
            text(f"TRUNCATE {INDEX_TABLES}, {CHAT_TABLES}, {EVAL_TABLES} RESTART IDENTITY CASCADE")
        )
    yield eng
    await dispose_engine()


@pytest.fixture
def vault(tmp_path) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    return root


@pytest.fixture
def make_settings(vault):
    def make(**overrides) -> Settings:
        base = {
            "vault_root": vault,
            "database_url": URL,
            "ingest_debounce": 0.2,
            "move_window": 0.5,
            "reconcile_interval": 600,
            "ingest_heartbeat_file": vault.parent / "hb",
            "chunk_max_tokens": 20,
            # Tests that exercise folder summaries turn them on with a fake summary model.
            "folder_summaries_enabled": False,
        }
        return Settings(**{**base, **overrides})

    return make


def write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path
