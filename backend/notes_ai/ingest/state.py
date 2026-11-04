"""`service_state` keys published by ingest and read by /health (and later /index/status)."""

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

LAST_RECONCILE = "ingest.last_reconcile"
VAULT_GUARD = "ingest.vault_guard"


async def set_state(conn: AsyncConnection, key: str, value: dict[str, Any]) -> None:
    await conn.execute(
        text(
            "INSERT INTO service_state (key, value, updated_at) "
            "VALUES (:k, CAST(:v AS jsonb), now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()"
        ),
        {"k": key, "v": json.dumps(value)},
    )


async def clear_state(conn: AsyncConnection, key: str) -> None:
    await conn.execute(text("DELETE FROM service_state WHERE key = :k"), {"k": key})


async def get_states(conn: AsyncConnection, *keys: str) -> dict[str, dict[str, Any]]:
    rows = await conn.execute(
        text("SELECT key, value, updated_at FROM service_state WHERE key = ANY(:keys)"),
        {"keys": list(keys)},
    )
    return {r.key: {**r.value, "updated_at": r.updated_at.isoformat()} for r in rows}
