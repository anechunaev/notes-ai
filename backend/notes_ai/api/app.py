from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from notes_ai import __version__
from notes_ai.api import (
    approvals,
    auth,
    changes,
    clients,
    feedback,
    health,
    metrics,
    notes,
    sessions,
    ws,
)
from notes_ai.api.errors import ApiError, handle_api_error, handle_notes_error
from notes_ai.api.security import HostOriginGuard
from notes_ai.core.config import get_settings
from notes_ai.core.db import dispose_engine, get_engine
from notes_ai.core.errors import NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.obs import tracing
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.runtime import runtime

log = get_logger(__name__)

# Container healthchecks call these on 127.0.0.1 without an Origin; keep them reachable.
GUARD_EXEMPT = ("/api/health/live",)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    log.info("api.startup", version=__version__)
    overrides = app.state.runtime_overrides
    # Real models (no test overrides): also prewarm them and run the retention job.
    background = "models" not in overrides
    async with runtime(
        get_settings(), get_engine(), service="api", background=background, **overrides
    ) as rt:
        app.state.runtime = rt
        yield
    await dispose_engine()
    log.info("api.shutdown")


def create_app(**runtime_overrides) -> FastAPI:
    """`runtime_overrides` (models, searcher) let tests run the real app with fake models."""
    settings = get_settings()
    app = FastAPI(
        title="Notes AI",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
    )
    app.state.runtime_overrides = runtime_overrides

    @app.middleware("http")
    async def request_context(request: Request, call_next) -> Response:
        request_id = request.headers.get("x-request-id") or str(uuid7())
        with structlog.contextvars.bound_contextvars(request_id=request_id):
            response = await call_next(request)
        response.headers["x-request-id"] = request_id
        response.headers.setdefault("cache-control", "no-store")
        return response

    app.add_middleware(
        HostOriginGuard,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
        exempt_paths=GUARD_EXEMPT,
    )
    tracing.instrument(app)  # outermost: the span covers the guard's rejections too

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.exception("api.unhandled_error")
        return JSONResponse({"error": {"code": "internal", "message": "internal error"}}, 500)

    app.add_exception_handler(NotesAIError, handle_notes_error)
    app.add_exception_handler(ApiError, handle_api_error)
    app.include_router(health.router, prefix="/api")
    app.include_router(auth.router, prefix="/api")
    app.include_router(sessions.router, prefix="/api")
    app.include_router(notes.router, prefix="/api")
    app.include_router(approvals.router, prefix="/api")
    app.include_router(changes.router, prefix="/api")
    app.include_router(clients.router, prefix="/api")
    app.include_router(feedback.router, prefix="/api")
    app.include_router(metrics.router, prefix="/api")
    app.include_router(ws.router)
    return app
