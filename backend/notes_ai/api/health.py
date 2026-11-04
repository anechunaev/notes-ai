from fastapi import APIRouter, Response

from notes_ai.core.config import get_settings
from notes_ai.health import health_report

router = APIRouter(tags=["ops"])


@router.get("/health")
async def health(response: Response) -> dict:
    """Per-dependency status: db, llm, embed, rerank, vault, ingest_lag."""
    report = await health_report(get_settings(), vault_mode="rw")
    if report["status"] == "down":
        response.status_code = 503
    return report


@router.get("/health/live")
async def live() -> dict:
    """Liveness only (container healthcheck). Doesn't touch dependencies."""
    return {"status": "ok"}
