"""Host/Origin allowlist on HTTP and the WebSocket upgrade, and the auth primitives."""

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from notes_ai.api.auth import csrf_ok, hash_password, verify_password
from notes_ai.api.security import HostOriginGuard, host_name

WS_URL = "ws://localhost:5173/ws"


def make_app() -> FastAPI:
    app = FastAPI()

    @app.get("/x")
    async def x():
        return {"ok": True}

    @app.post("/x")
    async def post_x():
        return {"ok": True}

    @app.get("/live")
    async def live():
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    app.add_middleware(
        HostOriginGuard,
        allowed_hosts=["localhost", "127.0.0.1"],
        allowed_origins=["http://localhost:5173"],
        exempt_paths=["/live"],
    )
    return app


@pytest.fixture
def client():
    return TestClient(make_app(), base_url="http://localhost:5173")


def test_host_name():
    assert host_name("127.0.0.1:5173") == "127.0.0.1"
    assert host_name("LocalHost") == "localhost"
    assert host_name("[::1]:8000") == "::1"
    assert host_name("evil.example") == "evil.example"


def test_allowed_host_and_origin(client):
    assert client.get("/x").status_code == 200
    assert client.post("/x", headers={"Origin": "http://localhost:5173"}).status_code == 200


def test_rebinding_host_rejected(client):
    resp = client.get("/x", headers={"Host": "attacker.example:5173"})
    assert resp.status_code == 403
    assert resp.json()["error"]["message"] == "host not allowed"


def test_cross_origin_rejected(client):
    for origin in ("http://evil.example", "null", "http://localhost:5174"):
        resp = client.post("/x", headers={"Origin": origin})
        assert resp.status_code == 403, origin


def test_exempt_path_skips_checks(client):
    assert client.get("/live", headers={"Host": "api:8000"}).status_code == 200


def test_websocket_requires_allowed_origin(client):
    with client.websocket_connect(WS_URL, headers={"Origin": "http://localhost:5173"}) as ws:
        assert ws.receive_text() == "hi"
    for headers in ({}, {"Origin": "http://evil.example"}, {"Host": "evil.example"}):
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(WS_URL, headers=headers):
            pass


def test_password_hash_roundtrip():
    h = hash_password("correct horse")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "correct horse")
    assert not verify_password(h, "wrong")
    assert not verify_password("not-a-hash", "x")


def test_csrf_compare():
    assert csrf_ok("abc", "abc")
    assert not csrf_ok("abc", "abd")
    assert not csrf_ok("abc", None)
