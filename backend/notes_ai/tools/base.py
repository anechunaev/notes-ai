"""Shared tool plumbing (§2.5): specs, the result envelope and the per-call context.

Tools are used by the agent (`tools/runner.py`), the REST undo endpoint and, in M4, MCP. They take
a `ToolContext` naming *who* calls (the client, and the session/run when there is one); the client
is the permission subject, never the LLM.
"""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.errors import NotesAIError
from notes_ai.policy.clients import Client
from notes_ai.policy.scope import Scope
from notes_ai.vault.fs import VaultFS

Tier = Literal["read", "create", "modify", "destructive"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    tier: Tier
    input_model: type[BaseModel]
    description: str
    idempotent: bool = True


@dataclass
class ToolContext:
    engine: AsyncEngine
    vault: VaultFS
    settings: Settings
    client: Client
    session_id: UUID | None = None
    run_id: UUID | None = None
    searcher: Any = None  # SearchBackend; only the read tools need it

    @property
    def scope(self) -> Scope:
        """The client's scope with the global excludes denied."""
        return self.client.scope.with_excludes(self.settings.exclude_globs)


@dataclass(frozen=True)
class Grant:
    """Why a gated write may run: an approved `approvals` row, or the owner acting directly
    (e.g. clicking Undo in the Activity view is itself the approval)."""

    approval_id: UUID | None = None
    direct: bool = False


@dataclass
class Proposal:
    """A validated write, ready to apply or to show for approval. `preview` is computed by code
    from the real file, never taken from the LLM."""

    tool: str
    tier: Tier
    args: dict[str, Any]
    args_hash: str
    paths: list[str]
    preview: dict[str, Any]
    # The file's hash the proposal was made against (None: the target must not exist).
    expected_hash: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def err(exc: NotesAIError) -> dict[str, Any]:
    return {"ok": False, "error": exc.to_dict()}
