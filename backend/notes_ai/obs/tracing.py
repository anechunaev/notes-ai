"""OpenTelemetry export (§3.1): OTLP/HTTP to Phoenix when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.

LangChain/LangGraph calls are traced by OpenInference, HTTP requests by the ASGI middleware.
Postgres stays the source of truth for metrics and audit; this is for trace browsing only, so
nothing here may fail a request: without an endpoint every function is a no-op.
"""

from collections.abc import MutableMapping
from typing import Any

from notes_ai.core.config import Settings
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

_enabled = False


def enabled() -> bool:
    return _enabled


def configure_tracing(service: str, settings: Settings) -> bool:
    global _enabled
    endpoint = (settings.otel_exporter_otlp_endpoint or "").strip()
    if _enabled or not endpoint:
        return _enabled
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": f"notes-ai-{service}"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    LangChainInstrumentor().instrument(tracer_provider=provider)
    _enabled = True
    log.info("otel.enabled", endpoint=endpoint)
    return True


def instrument(app: Any) -> None:
    """Add the OTel ASGI middleware to a Starlette/FastAPI app (api, and the MCP app)."""
    if not _enabled:
        return
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

    app.add_middleware(OpenTelemetryMiddleware)


def add_trace_id(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """structlog processor: the current span's trace id, so log lines link to Phoenix."""
    if _enabled and "trace_id" not in event_dict:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            event_dict["trace_id"] = format(ctx.trace_id, "032x")
    return event_dict
