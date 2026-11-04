"""Degraded-mode state (§4.1), shared by every process and shown as a banner in the web UI.

Call sites report what they just saw (`report("rerank", ok=False, detail=...)`): the searcher,
the LLM calls in the graph, prewarm, ingest's worker. A change of state is written to
`service_state['degraded.<dep>']` (deleted on recovery) and announced with
`NOTIFY system_events '<json>'` carrying the full set, so every api/mcp process forwards a
transient `system.degraded {deps}` event to its WebSocket clients. Each process keeps its last
known state and updates it from the notifications, so only transitions touch the database and a
recovery seen by one process clears a failure reported by another.
"""

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from notes_ai.core.time import utcnow
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

CHANNEL = "system_events"
PREFIX = "degraded."
DEPENDENCIES = ("llm", "embed", "rerank", "vault")


async def current(conn: AsyncConnection) -> dict[str, dict[str, Any]]:
    """`{dep: {detail, since, service}}` for every degraded dependency."""
    rows = await conn.execute(
        text("SELECT key, value FROM service_state WHERE key LIKE :p"), {"p": f"{PREFIX}%"}
    )
    return {r.key.removeprefix(PREFIX): dict(r.value) for r in rows}


def event(deps: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The transient WS event for a degraded set."""
    return {"id": None, "session_id": None, "type": "system.degraded", "payload": {"deps": deps}}


class DegradedTracker:
    def __init__(self, engine: AsyncEngine | None, service: str):
        self.engine = engine
        self.service = service
        self._degraded: dict[str, bool] = {}  # dep → degraded, as last seen by this process

    def is_degraded(self, dep: str) -> bool:
        return self._degraded.get(dep, False)

    def observe(self, deps: dict[str, Any]) -> None:
        """Another process announced the set (bus): adopt it."""
        for dep in DEPENDENCIES:
            self._degraded[dep] = dep in deps

    async def report(self, dep: str, *, ok: bool, detail: str | None = None) -> None:
        """Record what a call just saw. Cheap when nothing changed; never raises."""
        if self._degraded.get(dep) is (not ok):
            return
        first = dep not in self._degraded
        self._degraded[dep] = not ok
        if self.engine is None:
            return
        if ok and not first:
            log.info("system.recovered", dependency=dep)
        elif not ok:
            log.warning("system.degraded", dependency=dep, detail=(detail or "")[:200])
        try:
            async with self.engine.begin() as conn:
                key = f"{PREFIX}{dep}"
                if ok:
                    gone = (
                        await conn.execute(
                            text("DELETE FROM service_state WHERE key = :k RETURNING key"),
                            {"k": key},
                        )
                    ).first()
                    if gone is None:  # it wasn't degraded anywhere: nothing to announce
                        return
                else:
                    value = {
                        "detail": (detail or "")[:300],
                        "since": utcnow().isoformat(),
                        "service": self.service,
                    }
                    await conn.execute(
                        text(
                            "INSERT INTO service_state (key, value, updated_at) "
                            "VALUES (:k, CAST(:v AS jsonb), now()) ON CONFLICT (key) DO UPDATE "
                            "SET value = EXCLUDED.value, updated_at = now()"
                        ),
                        {"k": key, "v": json.dumps(value)},
                    )
                deps = await current(conn)
                await conn.execute(
                    text("SELECT pg_notify(:ch, :body)"),
                    {"ch": CHANNEL, "body": json.dumps({"deps": deps})},
                )
        except Exception as exc:  # the banner is best effort; the call site goes on
            self._degraded.pop(dep, None)  # try again on the next report
            log.warning("system.degraded_report_failed", error=str(exc)[:200])


class NullTracker(DegradedTracker):
    def __init__(self) -> None:
        super().__init__(None, "none")
