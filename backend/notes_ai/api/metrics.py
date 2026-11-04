"""Metrics (§3.2 online metrics): `GET /metrics/summary` for the Metrics view."""

from fastapi import APIRouter, Query

from notes_ai.api.auth import Owner
from notes_ai.core.db import get_engine
from notes_ai.obs import metrics

router = APIRouter(tags=["metrics"])


@router.get("/metrics/summary")
async def metrics_summary(
    principal: Owner,
    days: int = Query(7, ge=1, le=365),
    by: metrics.Slice = "route",
):
    principal.client.require("read")
    async with get_engine().connect() as conn:
        return await metrics.summary(conn, days=days, by=by)
