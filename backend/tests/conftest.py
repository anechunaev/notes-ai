import pytest

from notes_ai.core.config import get_settings


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    """Keep tests independent of the developer's .env and config/notes-ai.yaml."""
    monkeypatch.setenv("NOTES_AI_CONFIG", str(tmp_path / "absent.yaml"))
    monkeypatch.setitem(
        __import__("notes_ai.core.config", fromlist=["Settings"]).Settings.model_config,
        "env_file",
        None,
    )
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
