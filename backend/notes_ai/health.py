"""Dependency health checks shared by api, mcp and ingest (ARCHITECTURE §4.1 "Health").

Each check returns `ok`, `degraded` or `down`. The overall status is `down` only when the
database is down (services can't work without it); any other non-ok check makes it `degraded`.
"""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import httpx
from sqlalchemy import text

from notes_ai.core.config import Settings
from notes_ai.core.db import get_engine
from notes_ai.core.time import utcnow
from notes_ai.ingest import reembed, state

Status = Literal["ok", "degraded", "down"]
VaultMode = Literal["ro", "rw"]
REQUIRED_EXTENSIONS = frozenset({"vector", "pg_trgm", "unaccent", "pgcrypto"})
BACKEND_DIR = Path(__file__).resolve().parents[1]


@dataclass
class CheckResult:
    status: Status
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    latency_ms: int = 0


Check = Callable[[], Awaitable[CheckResult]]


@lru_cache
def alembic_head() -> str | None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(os.environ.get("ALEMBIC_CONFIG", BACKEND_DIR / "alembic.ini"))
    return ScriptDirectory.from_config(cfg).get_current_head()


async def check_db() -> CheckResult:
    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))
        exts = set((await conn.execute(text("SELECT extname FROM pg_extension"))).scalars())
        version = (
            await conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
        ).scalar_one_or_none()
    head = alembic_head()
    missing = sorted(REQUIRED_EXTENSIONS - exts)
    detail = {"schema_version": version, "schema_head": head, "missing_extensions": missing}
    if missing or version != head:
        return CheckResult("degraded", detail, "schema not at head or extensions missing")
    return CheckResult("ok", detail)


def _model_present(models: list[dict[str, Any]], wanted: str) -> bool:
    names = {m.get("name") for m in models} | {m.get("model") for m in models}
    return wanted in names or f"{wanted}:latest" in names


async def check_ollama_model(client: httpx.AsyncClient, base_url: str, model: str) -> CheckResult:
    resp = await client.get(f"{base_url.rstrip('/')}/api/tags")
    resp.raise_for_status()
    present = _model_present(resp.json().get("models", []), model)
    detail = {"url": base_url, "model": model, "reachable": True, "model_present": present}
    if not present:
        return CheckResult("degraded", detail, f"model {model!r} not pulled")
    return CheckResult("ok", detail)


async def check_rerank(client: httpx.AsyncClient, url: str) -> CheckResult:
    resp = await client.get(f"{url.rstrip('/')}/health")
    resp.raise_for_status()
    return CheckResult("ok", {"url": url})


async def _rerank_disabled() -> CheckResult:
    return CheckResult("ok", {"disabled": True})


async def check_vault(root: Path, mode: VaultMode) -> CheckResult:
    return await asyncio.to_thread(_check_vault_sync, root, mode)


def _check_vault_sync(root: Path, mode: VaultMode) -> CheckResult:
    detail: dict[str, Any] = {"root": str(root), "expected_mode": mode}
    if not root.is_dir():
        return CheckResult("down", detail, "vault directory missing")
    if not os.access(root, os.R_OK | os.X_OK):
        return CheckResult("down", detail, "vault not readable")
    writable = os.access(root, os.W_OK)
    detail["writable"] = writable
    if mode == "rw" and not writable:
        return CheckResult("degraded", detail, "vault expected writable but is read-only")
    return CheckResult("ok", detail)


async def check_ingest_lag() -> CheckResult:
    """Index lag (§4.2) plus ingest's published state; degraded while deletes are held."""
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT count(*) FILTER (WHERE status = 'queued') AS queued, "
                    "  count(*) FILTER (WHERE status = 'failed') AS failed, "
                    "  min(created_at) FILTER (WHERE status = 'queued') AS oldest "
                    "FROM ingest_jobs"
                )
            )
        ).one()
        states = await state.get_states(conn, state.LAST_RECONCILE, state.VAULT_GUARD)
        reembedding = await reembed.progress(conn)
    lag = (utcnow() - row.oldest).total_seconds() if row.oldest else 0.0
    detail = {
        "queued": row.queued,
        "failed": row.failed,
        "lag_seconds": round(lag, 1),
        "last_reconcile": states.get(state.LAST_RECONCILE, {}).get("at"),
    }
    if reembedding is not None:
        detail["reembed"] = reembedding
    if guard := states.get(state.VAULT_GUARD):
        detail["vault_guard"] = guard
        return CheckResult("degraded", detail, f"deletes held: {guard.get('reason')}")
    return CheckResult("ok", detail)


def default_checks(
    settings: Settings, client: httpx.AsyncClient, vault_mode: VaultMode
) -> dict[str, Check]:
    return {
        "db": check_db,
        "llm": lambda: check_ollama_model(client, settings.llm_base_url, settings.chat_model),
        "embed": lambda: check_ollama_model(
            client, settings.embed_base_url or settings.llm_base_url, settings.embed_model
        ),
        "rerank": (
            (lambda: check_rerank(client, settings.rerank_url))
            if settings.rerank_enabled
            else _rerank_disabled
        ),
        "vault": lambda: check_vault(settings.vault_root, vault_mode),
        "ingest_lag": check_ingest_lag,
    }


async def _run_one(check: Check, timeout_s: float) -> CheckResult:
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(check(), timeout_s)
    except TimeoutError:
        result = CheckResult("down", error=f"timeout after {timeout_s:g}s")
    except Exception as exc:  # health must report, never raise
        result = CheckResult("down", error=f"{type(exc).__name__}: {exc}"[:300])
    result.latency_ms = int((time.perf_counter() - started) * 1000)
    return result


async def run_checks(checks: dict[str, Check], timeout_s: float) -> dict[str, Any]:
    results = await asyncio.gather(*(_run_one(c, timeout_s) for c in checks.values()))
    by_name = dict(zip(checks, results, strict=True))
    if "db" in by_name and by_name["db"].status == "down":
        overall: Status = "down"
    elif any(r.status != "ok" for r in by_name.values()):
        overall = "degraded"
    else:
        overall = "ok"
    return {
        "status": overall,
        "checked_at": utcnow().isoformat(),
        "checks": {name: asdict(r) for name, r in by_name.items()},
    }


async def _degraded_now() -> dict[str, Any]:
    from notes_ai.obs import degraded

    async with get_engine().connect() as conn:
        return await degraded.current(conn)


async def health_report(settings: Settings, vault_mode: VaultMode) -> dict[str, Any]:
    """The probes, plus `degraded`: what live calls reported (obs/degraded.py), which is what
    the UI banner shows. A probe can pass while calls fail (e.g. timeouts under load)."""
    timeout_s = settings.health_check_timeout.total_seconds()
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        report = await run_checks(default_checks(settings, client, vault_mode), timeout_s)
    try:
        report["degraded"] = await asyncio.wait_for(_degraded_now(), timeout_s)
    except Exception:  # db down: the db check already says so
        report["degraded"] = {}
    if report["degraded"] and report["status"] == "ok":
        report["status"] = "degraded"
    return report
