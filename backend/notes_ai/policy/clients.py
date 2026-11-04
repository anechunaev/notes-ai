"""Clients (the web UI, each MCP token) and their scopes (§2.10)."""

import json
import secrets
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import sha256_text
from notes_ai.core.ids import uuid7
from notes_ai.policy.scope import Scope

ALL_SCOPES = ("read", "create", "modify", "delete", "approve", "sessions", "admin")


@dataclass(frozen=True)
class Client:
    id: UUID | None
    name: str
    kind: str
    scopes: tuple[str, ...]
    path_allow: tuple[str, ...] = ("**",)
    path_deny: tuple[str, ...] = ()
    # Per-tier approval policy, e.g. {"modify": "auto"}. `destructive` is ignored (§1.4).
    policy_overrides: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Any) -> "Client":
        return cls(
            id=row.id,
            name=row.name,
            kind=row.kind,
            scopes=tuple(row.scopes),
            path_allow=tuple(row.path_allow),
            path_deny=tuple(row.path_deny),
            policy_overrides=dict(row.policy_overrides or {}),
        )

    @classmethod
    def local_owner(cls) -> "Client":
        """Operator access from the CLI inside the container: no row, every scope."""
        return cls(id=None, name="cli", kind="web", scopes=ALL_SCOPES)

    @property
    def scope(self) -> Scope:
        return Scope(self.path_allow, self.path_deny)

    def require(self, *scopes: str) -> None:
        missing = [s for s in scopes if s not in self.scopes]
        if missing:
            raise NotesAIError(ErrorCode.FORBIDDEN, f"client lacks scope: {', '.join(missing)}")


_COLUMNS = "id, name, kind, scopes, path_allow, path_deny, policy_overrides"


async def load_client(conn: AsyncConnection, client_id: UUID) -> Client | None:
    row = (
        await conn.execute(
            text(f"SELECT {_COLUMNS} FROM clients WHERE id = :id AND revoked_at IS NULL"),
            {"id": client_id},
        )
    ).first()
    return Client.from_row(row) if row else None


async def web_client(conn: AsyncConnection) -> Client | None:
    """The owner's web UI client, created by `/auth/setup`."""
    row = (
        await conn.execute(
            text(
                f"SELECT {_COLUMNS} FROM clients WHERE kind = 'web' AND revoked_at IS NULL "
                "ORDER BY created_at LIMIT 1"
            )
        )
    ).first()
    return Client.from_row(row) if row else None


# -- admin: MCP tokens (§2.10, §4.3) -----------------------------------------------------------

TOKEN_PREFIX = "nai_"
OVERRIDABLE_TIERS = ("create", "modify")
_ADMIN_COLUMNS = f"{_COLUMNS}, created_at, revoked_at"


def new_token() -> str:
    """32 random bytes, shown once. Only sha256 of the whole token is stored."""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return sha256_text(token.strip())


def validate_grants(
    scopes: list[str] | None = None, policy_overrides: dict[str, str] | None = None
) -> None:
    if scopes is not None:
        unknown = sorted(set(scopes) - set(ALL_SCOPES))
        if unknown:
            raise NotesAIError(ErrorCode.INVALID_ARGS, f"unknown scope: {', '.join(unknown)}")
    for tier, value in (policy_overrides or {}).items():
        if tier not in OVERRIDABLE_TIERS:
            # destructive can't be relaxed by anything (§1.4).
            raise NotesAIError(ErrorCode.INVALID_ARGS, f"tier {tier!r} has no policy override")
        if value not in ("auto", "approve"):
            raise NotesAIError(ErrorCode.INVALID_ARGS, f"policy must be auto or approve: {value!r}")


def client_dict(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "scopes": list(row.scopes),
        "path_allow": list(row.path_allow),
        "path_deny": list(row.path_deny),
        "policy_overrides": dict(row.policy_overrides or {}),
        "created_at": row.created_at.isoformat(),
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
    }


async def _audit(conn: AsyncConnection, actor: UUID | None, action: str, client_id: UUID) -> None:
    await conn.execute(
        text(
            "INSERT INTO audit_log (actor_client_id, action, target_path, outcome) "
            "VALUES (:actor, :action, :target, 'applied')"
        ),
        {"actor": actor, "action": action, "target": f"client:{client_id}"},
    )


async def list_clients(conn: AsyncConnection, *, include_revoked: bool = True) -> list[dict]:
    where = "" if include_revoked else "WHERE revoked_at IS NULL"
    rows = await conn.execute(
        text(f"SELECT {_ADMIN_COLUMNS} FROM clients {where} ORDER BY created_at")
    )
    return [client_dict(r) for r in rows]


async def create_client(
    conn: AsyncConnection,
    *,
    name: str,
    scopes: list[str],
    path_allow: list[str] | None = None,
    path_deny: list[str] | None = None,
    policy_overrides: dict[str, str] | None = None,
    actor: UUID | None = None,
    kind: str = "mcp",
) -> tuple[dict[str, Any], str]:
    """Create an MCP client (or an `eval` one for the eval runner, which never uses its token).
    Returns the row and its bearer token (the only time it's shown)."""
    if kind not in ("mcp", "eval"):
        raise NotesAIError(ErrorCode.INVALID_ARGS, f"cannot create a {kind} client")
    validate_grants(scopes, policy_overrides)
    token = new_token()
    row = (
        await conn.execute(
            text(
                f"""
                INSERT INTO clients (id, name, kind, token_hash, scopes, path_allow, path_deny,
                                     policy_overrides)
                VALUES (:id, :name, :kind, :th, :scopes, :allow, :deny, CAST(:po AS jsonb))
                RETURNING {_ADMIN_COLUMNS}
                """
            ),
            {
                "id": uuid7(),
                "name": name,
                "kind": kind,
                "th": token_hash(token),
                "scopes": sorted(set(scopes), key=ALL_SCOPES.index),
                "allow": path_allow or ["**"],
                "deny": path_deny or [],
                "po": json.dumps(policy_overrides or {}),
            },
        )
    ).one()
    await _audit(conn, actor, "client.create", row.id)
    return client_dict(row), token


async def update_client(
    conn: AsyncConnection,
    client_id: UUID,
    *,
    actor: UUID | None = None,
    name: str | None = None,
    scopes: list[str] | None = None,
    path_allow: list[str] | None = None,
    path_deny: list[str] | None = None,
    policy_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    validate_grants(scopes, policy_overrides)
    row = (
        await conn.execute(
            text(f"SELECT {_ADMIN_COLUMNS} FROM clients WHERE id = :id FOR UPDATE"),
            {"id": client_id},
        )
    ).first()
    if row is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "client not found")
    if row.kind == "web" and scopes is not None and set(scopes) != set(ALL_SCOPES):
        raise NotesAIError(ErrorCode.FORBIDDEN, "the web UI client keeps every scope")
    row = (
        await conn.execute(
            text(
                f"""
                UPDATE clients SET name = :name, scopes = :scopes, path_allow = :allow,
                                   path_deny = :deny, policy_overrides = CAST(:po AS jsonb)
                WHERE id = :id RETURNING {_ADMIN_COLUMNS}
                """
            ),
            {
                "id": client_id,
                "name": name if name is not None else row.name,
                "scopes": (
                    sorted(set(scopes), key=ALL_SCOPES.index) if scopes is not None
                    else list(row.scopes)
                ),
                "allow": path_allow if path_allow is not None else list(row.path_allow),
                "deny": path_deny if path_deny is not None else list(row.path_deny),
                "po": json.dumps(
                    policy_overrides if policy_overrides is not None
                    else dict(row.policy_overrides or {})
                ),
            },
        )
    ).one()  # fmt: skip
    await _audit(conn, actor, "client.update", client_id)
    return client_dict(row)


async def revoke_client(
    conn: AsyncConnection, client_id: UUID, *, actor: UUID | None = None
) -> dict[str, Any]:
    row = (
        await conn.execute(
            text(f"SELECT {_ADMIN_COLUMNS} FROM clients WHERE id = :id FOR UPDATE"),
            {"id": client_id},
        )
    ).first()
    if row is None:
        raise NotesAIError(ErrorCode.NOT_FOUND, "client not found")
    if row.kind == "web":
        raise NotesAIError(ErrorCode.FORBIDDEN, "the web UI client can't be revoked")
    if row.revoked_at is None:
        row = (
            await conn.execute(
                text(
                    f"UPDATE clients SET revoked_at = now() WHERE id = :id "
                    f"RETURNING {_ADMIN_COLUMNS}"
                ),
                {"id": client_id},
            )
        ).one()
        await _audit(conn, actor, "client.revoke", client_id)
    return client_dict(row)


async def client_by_token(conn: AsyncConnection, token: str) -> Client | None:
    """The live MCP client holding this bearer token."""
    if not token.startswith(TOKEN_PREFIX):
        return None
    row = (
        await conn.execute(
            text(
                f"SELECT {_COLUMNS} FROM clients WHERE token_hash = :th AND kind = 'mcp' "
                "AND revoked_at IS NULL"
            ),
            {"th": token_hash(token)},
        )
    ).first()
    return Client.from_row(row) if row else None
