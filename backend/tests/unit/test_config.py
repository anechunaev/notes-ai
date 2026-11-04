from datetime import timedelta

import pytest

from notes_ai.core.config import Settings, parse_duration


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("24h", timedelta(hours=24)),
        ("10m", timedelta(minutes=10)),
        ("30d", timedelta(days=30)),
        ("500ms", timedelta(milliseconds=500)),
        ("15", timedelta(seconds=15)),
        (90, timedelta(seconds=90)),
    ],
)
def test_parse_duration(raw, expected):
    assert parse_duration(raw) == expected


def test_defaults_match_architecture():
    s = Settings()
    assert s.chat_model == "gpt-oss:20b"
    assert s.max_steps == 12 and s.max_writes == 5
    assert s.approval_ttl == timedelta(hours=24)
    assert s.reconcile_interval == timedelta(minutes=10)
    assert s.embed_dim == 1024


def test_model_fallbacks(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "big")
    monkeypatch.setenv("ROUTER_MODEL", "small")
    s = Settings()
    assert s.router_model == "small"
    assert s.summary_model == "small"
    assert s.judge_model == "big"
    assert s.embed_base_url == s.llm_base_url


def test_env_lists_and_durations(monkeypatch):
    monkeypatch.setenv("EXCLUDE_GLOBS", "Private/**, Journal/*.md")
    monkeypatch.setenv("APPROVAL_TTL", "2h")
    s = Settings()
    assert s.exclude_globs == ["Private/**", "Journal/*.md"]
    assert s.approval_ttl == timedelta(hours=2)


def test_yaml_below_env(monkeypatch, tmp_path):
    cfg = tmp_path / "notes-ai.yaml"
    cfg.write_text("chat_model: from-yaml\nrrf_k: 42\nexclude_globs: [a/**]\n")
    monkeypatch.setenv("NOTES_AI_CONFIG", str(cfg))
    monkeypatch.setenv("CHAT_MODEL", "from-env")
    s = Settings()
    assert s.chat_model == "from-env"
    assert s.rrf_k == 42
    assert s.exclude_globs == ["a/**"]


def test_database_url_assembly(monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "pw")
    monkeypatch.setenv("POSTGRES_HOST", "dbhost")
    assert Settings().sqlalchemy_url == "postgresql+psycopg://notes_ai:pw@dbhost:5432/notes_ai"
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@h:1/d")
    assert Settings().sqlalchemy_url == "postgresql+psycopg://u:p@h:1/d"
