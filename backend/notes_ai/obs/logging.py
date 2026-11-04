"""structlog JSON logging to stdout (ARCHITECTURE §3.1).

Context fields (run_id, session_id, ...) are bound with `bind_context` and merged into every line.
Stdlib loggers (uvicorn, alembic, httpx) are routed through the same processors.
"""

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

CONTEXT_KEYS = ("service", "run_id", "step_id", "session_id", "client_id", "trace_id")
# `token` but not token counts (`tokens_in`, `tokens_out`).
_SECRET_KEY_RE = re.compile(
    r"token(?!s_(?:in|out)\b)|password|secret|authorization|api[_-]?key|cookie", re.I
)
REDACTED = "[REDACTED]"


def redact_secrets(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Replace values of secret-looking keys, recursively through nested dicts."""

    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: REDACTED if _SECRET_KEY_RE.search(str(k)) else scrub(v) for k, v in value.items()
            }
        return value

    for key in list(event_dict):
        if _SECRET_KEY_RE.search(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = scrub(event_dict[key])
    return event_dict


def _trace_id(
    logger: Any, method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    from notes_ai.obs.tracing import add_trace_id

    return add_trace_id(logger, method, event_dict)


def configure_logging(service: str, level: str = "INFO") -> None:
    shared: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_secrets,
        _trace_id,
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "alembic", "fastmcp", "mcp"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)

    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(service=service)


def bind_context(**fields: Any) -> None:
    unknown = set(fields) - set(CONTEXT_KEYS) - {"request_id"}
    if unknown:
        raise ValueError(f"unknown log context keys: {sorted(unknown)}")
    structlog.contextvars.bind_contextvars(**fields)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.stdlib.get_logger(name)
