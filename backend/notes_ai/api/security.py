"""Host and Origin allowlist for HTTP and the WebSocket upgrade (§4.3, DNS-rebinding protection).

A rebinding page reaches 127.0.0.1 under its own hostname, so the `Host` header must be one of
`allowed_hosts`. Browsers send `Origin` on cross-origin and unsafe requests and on every WS
upgrade: when present it must be one of `allowed_origins`, and a WS upgrade without one is
refused. Non-browser clients (curl, the CLI) send no Origin and still need the CSRF token.
"""

import json
from collections.abc import Iterable

from starlette.types import ASGIApp, Receive, Scope, Send


def host_name(host: str) -> str:
    """`Host` header without the port: `127.0.0.1:5173` → `127.0.0.1`, `[::1]:80` → `::1`."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


class HostOriginGuard:
    def __init__(
        self,
        app: ASGIApp,
        allowed_hosts: Iterable[str],
        allowed_origins: Iterable[str],
        exempt_paths: Iterable[str] = (),
    ):
        self.app = app
        self.hosts = {h.strip().lower() for h in allowed_hosts}
        self.origins = {o.strip().lower().rstrip("/") for o in allowed_origins}
        self.exempt = set(exempt_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or scope["path"] in self.exempt:
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        reason = self._reject_reason(headers, websocket=scope["type"] == "websocket")
        if reason is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            # Closing before accept makes the server answer the upgrade with 403.
            await send({"type": "websocket.close", "code": 1008, "reason": reason})
        else:
            body = json.dumps(
                {"error": {"code": "forbidden", "message": reason, "retryable": False}}
            ).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

    def _reject_reason(self, headers: dict[str, str], *, websocket: bool) -> str | None:
        if host_name(headers.get("host", "")) not in self.hosts:
            return "host not allowed"
        origin = headers.get("origin")
        if origin is None:
            return "origin required" if websocket else None
        if origin.strip().lower().rstrip("/") not in self.origins:
            return "origin not allowed"
        return None
