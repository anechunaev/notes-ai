"""The approval policy: scopes, path globs, defaults, overrides; destructive is never auto."""

import pytest

from notes_ai.core.config import Settings
from notes_ai.policy.check import decide
from notes_ai.policy.clients import ALL_SCOPES, Client

SETTINGS = Settings(exclude_globs=["Private/**"])


def client(scopes=ALL_SCOPES, overrides=None, deny=()):
    return Client(None, "c", "mcp", tuple(scopes), ("**",), tuple(deny), overrides or {})


def test_defaults_per_tier():
    c = client()
    assert decide(c, "read", ["a.md"], SETTINGS).outcome == "auto"
    assert decide(c, "create", ["a.md"], SETTINGS).outcome == "auto"
    assert decide(c, "modify", ["a.md"], SETTINGS).outcome == "approve"
    assert decide(c, "destructive", ["a.md"], SETTINGS).outcome == "approve"


def test_overrides_relax_modify_and_tighten_create():
    c = client(overrides={"modify": "auto", "create": "approve"})
    assert decide(c, "modify", ["a.md"], SETTINGS).outcome == "auto"
    assert decide(c, "create", ["a.md"], SETTINGS).outcome == "approve"


@pytest.mark.parametrize("override", ["auto", "deny", "anything"])
def test_destructive_can_never_be_relaxed(override):
    c = client(overrides={"destructive": override, "delete": override})
    assert decide(c, "destructive", ["a.md"], SETTINGS).outcome == "approve"


def test_settings_cannot_relax_destructive():
    s = Settings(approval_modify="auto", approval_create="auto")
    assert decide(client(), "destructive", ["a.md"], s).outcome == "approve"


def test_missing_scope_and_paths_deny():
    readonly = client(scopes=("read", "sessions"))
    assert decide(readonly, "create", ["a.md"], SETTINGS).outcome == "deny"
    assert decide(readonly, "destructive", ["a.md"], SETTINGS).outcome == "deny"
    assert decide(client(deny=("Work/**",)), "modify", ["Work/x.md"], SETTINGS).outcome == "deny"
    assert decide(client(), "create", ["Private/x.md"], SETTINGS).outcome == "deny"
    # Every path of a move must be allowed.
    assert decide(client(deny=("Work/**",)), "modify", ["a.md", "Work/a.md"], SETTINGS).outcome == (
        "deny"
    )
