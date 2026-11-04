"""Runs the Alembic migrations against a real Postgres. Set TEST_DATABASE_URL to a scratch DB."""

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from notes_ai.health import BACKEND_DIR

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

EXPECTED_TABLES = {
    "clients", "owner", "web_sessions", "notes", "chunks", "note_links", "note_tags",
    "sessions", "messages", "session_events", "runs", "steps", "tool_calls", "run_evidence",
    "approvals", "feedback", "note_versions", "trash_items", "audit_log", "ingest_jobs",
    "user_prefs",
}  # fmt: skip


@pytest.fixture
def engine():
    cfg = Config(BACKEND_DIR / "alembic.ini")
    cfg.set_main_option("sqlalchemy.url", URL.replace("postgresql://", "postgresql+psycopg://", 1))
    command.upgrade(cfg, "head")
    eng = create_engine(cfg.get_main_option("sqlalchemy.url"))
    yield eng
    eng.dispose()
    command.downgrade(cfg, "base")


def test_schema_and_extensions(engine):
    with engine.connect() as conn:
        exts = set(conn.execute(text("SELECT extname FROM pg_extension")).scalars())
        tables = set(
            conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
        )
        hnsw = conn.execute(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'chunks_embedding_hnsw'")
        ).scalar_one()
    assert {"vector", "pg_trgm", "unaccent", "pgcrypto"} <= exts
    assert tables >= EXPECTED_TABLES
    assert "hnsw" in hnsw and "vector_cosine_ops" in hnsw


def test_chunk_tsv_is_unaccented(engine):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO notes (id, path, title, content_hash, size_bytes, mtime) "
                "VALUES (gen_random_uuid(), 'a.md', 'Café', 'h', 1, now())"
            )
        )
        conn.execute(
            text(
                "INSERT INTO chunks (id, note_id, ord, line_start, line_end, char_start, "
                "char_end, text, title_prefix, chunk_hash) "
                "SELECT gen_random_uuid(), id, 0, 1, 2, 0, 10, 'Crème brûlée', 'Café', 'c' "
                "FROM notes"
            )
        )
        hit = conn.execute(
            text(
                "SELECT count(*) FROM chunks "
                "WHERE tsv @@ websearch_to_tsquery('simple', f_unaccent('creme cafe'))"
            )
        ).scalar_one()
        conn.rollback()
    assert hit == 1


def test_audit_log_is_append_only(engine):
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO audit_log (action, outcome) VALUES ('test', 'ok')"))
    blocked = ("UPDATE audit_log SET outcome = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log")
    for stmt in blocked:
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as conn:
            conn.execute(text(stmt))
