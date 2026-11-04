"""The real FastAPI app (lifespan, auth, CSRF, Host/Origin guard, REST, WebSocket) on Postgres,
with fake models and a stub searcher."""

import asyncio
import itertools
import time

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, text
from starlette.websockets import WebSocketDisconnect

from notes_ai.core.config import get_settings
from notes_ai.core.hashing import sha256_bytes
from notes_ai.health import BACKEND_DIR
from notes_ai.orchestrator.models import Models
from notes_ai.orchestrator.runtime import setup_checkpointer
from tests.integration.conftest import CHAT_TABLES, EVAL_TABLES, INDEX_TABLES, URL, write
from tests.unit.test_act_graph import ToolChat, call, says
from tests.unit.test_graph import CHUNKS, StubSearcher

ORIGIN = "http://localhost:5173"
BASE = "http://localhost:5173"


def cycling(*replies: str) -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=(AIMessage(r) for r in itertools.cycle(replies)))


@pytest.fixture
def client(monkeypatch, tmp_path, request):
    if not URL:
        pytest.skip("TEST_DATABASE_URL not set")
    vault = tmp_path / "vault"
    write(vault, "Projects/Game Ideas.md", "# Game Ideas\n\n## Roguelike\nflooded library\n")
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("VAULT_ROOT", str(vault))
    monkeypatch.setenv("EXCLUDE_GLOBS", "Private/**")
    get_settings.cache_clear()
    sa_url = URL.replace("postgresql://", "postgresql+psycopg://", 1)
    cfg = Config(BACKEND_DIR / "alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sa_url)
    command.upgrade(cfg, "head")
    asyncio.run(setup_checkpointer(get_settings()))
    eng = create_engine(sa_url)
    with eng.begin() as conn:
        conn.execute(
            text(f"TRUNCATE {INDEX_TABLES}, {CHAT_TABLES}, {EVAL_TABLES} RESTART IDENTITY CASCADE")
        )
    eng.dispose()

    from notes_ai.api.app import create_app

    # Tests can pass their own models with `@pytest.mark.parametrize(..., indirect=True)`.
    models = getattr(request, "param", None) or Models(
        chat=cycling("Your roguelike is set in a flooded library [1]."),
        router=cycling('{"route": "retrieve"}'),
        utility=cycling("q"),
        chat_name="fake:chat",
    )
    app = create_app(models=models, searcher=StubSearcher())
    with TestClient(app, base_url=BASE, headers={"Origin": ORIGIN}) as c:
        yield c


def test_auth_csrf_origin_and_chat_over_websocket(client):
    assert client.get("/api/auth/me").json() == {"authenticated": False, "setup_required": True}
    assert client.get("/api/sessions").status_code == 401
    assert client.post("/api/auth/setup", json={"password": "short"}).status_code == 400

    setup = client.post("/api/auth/setup", json={"password": "correct horse"})
    assert setup.status_code == 200
    cookie = setup.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    csrf = setup.json()["csrf_token"]
    assert client.post("/api/auth/setup", json={"password": "another one"}).status_code == 409

    # Unsafe requests need the CSRF token; foreign origins and hosts are refused outright.
    assert client.post("/api/sessions", json={}).status_code == 403
    hdr = {"X-CSRF-Token": csrf}
    evil = client.post("/api/sessions", json={}, headers={**hdr, "Origin": "http://evil.example"})
    assert evil.status_code == 403
    rebind = client.get("/api/sessions", headers={"Host": "attacker.example"})
    assert rebind.status_code == 403

    session = client.post("/api/sessions", json={}, headers=hdr).json()
    sid = session["id"]

    with client.websocket_connect("ws://localhost:5173/ws", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "subscribe", "session_id": sid, "last_event_id": 0})
        first = ws.receive_json()
        assert first["type"] == "session.created"
        assert ws.receive_json()["type"] == "subscribed"

        ws.send_json({"type": "user.message", "session_id": sid, "text": "where?", "csrf": "bad"})
        assert ws.receive_json()["payload"]["code"] == "csrf"

        ws.send_json({"type": "user.message", "session_id": sid, "text": "where?", "csrf": csrf})
        seen, deltas = [], []
        while True:
            event = ws.receive_json()
            seen.append(event["type"])
            if event["type"] == "message.delta":
                deltas.append(event["payload"]["delta"])
            if event["type"] == "message.completed":
                completed = event["payload"]["message"]
            if event["type"] in ("run.completed", "run.failed"):
                break
        last_id = event["id"]

    assert seen[0] == "message.created" and seen[-1] == "run.completed"
    assert "".join(deltas) == "Your roguelike is set in a flooded library [1]."
    assert completed["citations"][0]["chunk_id"] == str(CHUNKS[0].chunk_id)

    # Reconnect: replay from an earlier id returns exactly the missed persisted events.
    with client.websocket_connect("ws://localhost:5173/ws", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "subscribe", "session_id": sid, "last_event_id": last_id - 2})
        replayed = [ws.receive_json() for _ in range(3)]
    assert [e["id"] for e in replayed[:2]] == [last_id - 1, last_id]
    assert replayed[2]["type"] == "subscribed"

    messages = client.get(f"/api/sessions/{sid}/messages").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert client.get(f"/api/sessions/{sid}").json()["title"] == "where?"
    assert client.get("/api/sessions").json()["sessions"][0]["id"] == sid

    # The note side panel: content + hash through the path guard and scope.
    note = client.get("/api/notes/Projects/Game%20Ideas.md").json()
    assert note["content"].startswith("# Game Ideas") and len(note["content_hash"]) == 64
    assert client.get("/api/notes/Private/x.md").status_code == 403
    assert client.get("/api/notes/../etc/passwd.md").status_code in (400, 403, 404)
    assert client.get("/api/notes/Nope.md").status_code == 404

    # WS without a session cookie is refused.
    client.cookies.clear()
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("ws://localhost:5173/ws", headers={"Origin": ORIGIN}),
    ):
        pass


def test_login_and_logout(client):
    client.post("/api/auth/setup", json={"password": "correct horse"})
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
    login = client.post("/api/auth/login", json={"password": "correct horse"})
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]
    assert client.get("/api/auth/me").json()["authenticated"] is True
    assert client.post("/api/auth/logout").status_code == 403  # CSRF
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/auth/me").json()["authenticated"] is False


def test_archive_restore_and_delete(client):
    csrf = client.post("/api/auth/setup", json={"password": "correct horse"}).json()["csrf_token"]
    hdr = {"X-CSRF-Token": csrf}
    sid = client.post("/api/sessions", json={}, headers=hdr).json()["id"]
    sent = client.post(f"/api/sessions/{sid}/messages", json={"text": "where?"}, headers=hdr)
    assert sent.status_code == 202
    for _ in range(100):  # wait for the run to finish
        if client.get(f"/api/sessions/{sid}").json()["active_run_id"] is None and any(
            m["role"] == "assistant"
            for m in client.get(f"/api/sessions/{sid}/messages").json()["messages"]
        ):
            break
        time.sleep(0.05)

    def ids(status):
        return [s["id"] for s in client.get(f"/api/sessions?status={status}").json()["sessions"]]

    archived = client.patch(f"/api/sessions/{sid}", json={"status": "archived"}, headers=hdr)
    assert archived.json()["status"] == "archived"
    assert sid not in ids("active") and sid in ids("archived")
    client.patch(f"/api/sessions/{sid}", json={"status": "active"}, headers=hdr)
    assert sid in ids("active") and sid not in ids("archived")

    assert client.delete(f"/api/sessions/{sid}").status_code == 403  # CSRF
    with client.websocket_connect("ws://localhost:5173/ws", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "subscribe", "session_id": sid, "last_event_id": 10**9})
        assert ws.receive_json()["type"] == "subscribed"
        assert client.delete(f"/api/sessions/{sid}", headers=hdr).status_code == 204
        assert ws.receive_json()["type"] == "session.deleted"

    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert client.delete(f"/api/sessions/{sid}", headers=hdr).status_code == 404
    assert sid not in ids("active") + ids("archived")


GAME = "# Game Ideas\n\n## Roguelike\nflooded library\n"
GAME_HASH = sha256_bytes(GAME.encode())
ACT_MODELS = Models(
    chat=ToolChat(
        messages=iter(
            [
                says("", call("read_note", path="Projects/Game Ideas.md")),
                says(
                    "",
                    call(
                        "edit_note",
                        path="Projects/Game Ideas.md",
                        base_hash=GAME_HASH,
                        patch=[{"find": "flooded", "replace": "sunken"}],
                    ),
                ),
                says("Changed it to a sunken library."),
            ]
        )
    ),
    router=cycling('{"route": "act"}'),
    utility=cycling("q"),
    chat_name="fake:chat",
)


def wait_for(fn, tries=200):
    for _ in range(tries):
        if value := fn():
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.mark.parametrize("client", [ACT_MODELS], indirect=True)
def test_approve_over_rest_then_undo_from_activity(client):
    csrf = client.post("/api/auth/setup", json={"password": "correct horse"}).json()["csrf_token"]
    hdr = {"X-CSRF-Token": csrf}
    vault = get_settings().vault_root
    sid = client.post("/api/sessions", json={}, headers=hdr).json()["id"]
    client.post(f"/api/sessions/{sid}/messages", json={"text": "sunken, not flooded"}, headers=hdr)

    def pending():
        r = client.get(f"/api/approvals?status=pending&session_id={sid}")
        assert r.status_code == 200
        return r.json()["approvals"]

    [approval] = wait_for(pending)
    assert approval["tool"] == "edit_note" and "+sunken library" in approval["preview"]["diff"]
    assert "args" not in approval  # the preview is what clients show
    assert client.get(f"/api/sessions/{sid}").json()["active_run_id"] is not None

    url = f"/api/approvals/{approval['id']}"
    assert client.post(url, json={"decision": "approve"}).status_code == 403  # CSRF
    assert client.post(url, json={"decision": "maybe"}, headers=hdr).status_code == 422
    decided = client.post(url, json={"decision": "approve"}, headers=hdr)
    assert decided.status_code == 200 and decided.json()["approval"]["status"] == "approved"
    assert client.post(url, json={"decision": "approve"}, headers=hdr).status_code == 409

    wait_for(lambda: client.get(f"/api/sessions/{sid}").json()["active_run_id"] is None)
    assert (vault / "Projects/Game Ideas.md").read_text() == GAME.replace("flooded", "sunken")
    answer = client.get(f"/api/sessions/{sid}/messages").json()["messages"][-1]
    [change] = answer["meta"]["changes"]

    changes = client.get("/api/changes").json()["changes"]
    assert changes[0]["change_id"] == change["change_id"] and changes[0]["reason"] == "edit"
    undo_url = f"/api/changes/{change['change_id']}/undo"
    assert client.post(undo_url).status_code == 403  # CSRF
    undone = client.post(undo_url, headers=hdr)
    assert undone.status_code == 200, undone.text
    assert (vault / "Projects/Game Ideas.md").read_text() == GAME
    assert client.post(undo_url, headers=hdr).status_code == 409  # already undone

    changes = client.get("/api/changes").json()["changes"]
    assert [c["reason"] for c in changes] == ["undo", "edit"]
    assert changes[1]["undone_by"] == changes[0]["change_id"]
    versions = client.get("/api/notes/Projects/Game%20Ideas.md/versions")
    assert versions.status_code == 200 and len(versions.json()["versions"]) == 2
    assert client.get("/api/trash").json() == {"trash": []}

    with client.websocket_connect("ws://localhost:5173/ws", headers={"Origin": ORIGIN}) as ws:
        msg = {"type": "approval.decide", "approval_id": approval["id"], "decision": "approve"}
        ws.send_json({**msg, "csrf": "bad"})
        assert ws.receive_json()["payload"]["code"] == "csrf"
        ws.send_json({**msg, "csrf": csrf})
        assert ws.receive_json()["payload"]["code"] == "conflict"  # already decided


def test_clients_admin_and_the_session_feed(client):
    csrf = client.post("/api/auth/setup", json={"password": "correct horse"}).json()["csrf_token"]
    h = {"X-CSRF-Token": csrf}
    assert client.post("/api/clients", json={"name": "cc"}).status_code == 403  # no CSRF
    bad_policy = {"name": "cc", "policy_overrides": {"destructive": "auto"}}
    bad = client.post("/api/clients", json=bad_policy, headers=h)
    assert bad.status_code == 422
    created = client.post(
        "/api/clients",
        json={"name": "claude-code", "scopes": ["read", "create", "sessions"],
              "path_deny": ["Private/**"], "policy_overrides": {"modify": "auto"}},
        headers=h,
    )  # fmt: skip
    assert created.status_code == 201
    token, mcp = created.json()["token"], created.json()["client"]
    assert token.startswith("nai_") and mcp["kind"] == "mcp" and mcp["path_deny"] == ["Private/**"]
    listed = client.get("/api/clients").json()["clients"]
    assert [c["kind"] for c in listed] == ["web", "mcp"]
    assert all("token" not in c and "token_hash" not in c for c in listed)
    web_id = listed[0]["id"]
    assert client.delete(f"/api/clients/{web_id}", headers=h).status_code == 403
    patched = client.patch(f"/api/clients/{mcp['id']}", json={"scopes": ["read"]}, headers=h)
    assert patched.status_code == 200 and patched.json()["client"]["scopes"] == ["read"]
    revoked = client.delete(f"/api/clients/{mcp['id']}", headers=h)
    assert revoked.status_code == 200 and revoked.json()["client"]["revoked_at"]

    # The feed: a session created elsewhere (here: over REST, as MCP would) reaches a watcher
    # that never subscribed to it, and so does its run.
    with client.websocket_connect("ws://localhost:5173/ws", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "watch"})
        assert ws.receive_json()["type"] == "watching"
        sid = client.post("/api/sessions", json={}, headers=h).json()["id"]
        sent = client.post(f"/api/sessions/{sid}/messages", json={"text": "roguelike?"}, headers=h)
        assert sent.status_code == 202
        seen = []
        deadline = time.monotonic() + 10
        while ("run.completed", sid) not in seen and time.monotonic() < deadline:
            event = ws.receive_json()
            seen.append((event["type"], event["session_id"]))
    assert ("session.created", sid) in seen and ("run.completed", sid) in seen
    assert not any(t == "message.delta" for t, _ in seen)  # the feed carries list events only


def test_feedback_and_metrics_summary(client):
    csrf = client.post("/api/auth/setup", json={"password": "correct horse"}).json()["csrf_token"]
    hdr = {"X-CSRF-Token": csrf}
    sid = client.post("/api/sessions", json={}, headers=hdr).json()["id"]
    client.post(f"/api/sessions/{sid}/messages", json={"text": "game ideas?"}, headers=hdr)

    def answered():
        messages = client.get(f"/api/sessions/{sid}/messages").json()["messages"]
        return messages if len(messages) == 2 else None

    user, answer = wait_for(answered)
    assert answer["feedback"] is None

    url = f"/api/messages/{answer['id']}/feedback"
    assert client.post(url, json={"rating": "up"}).status_code == 403  # CSRF
    assert client.post(url, json={"rating": "meh"}, headers=hdr).status_code == 422
    user_url = f"/api/messages/{user['id']}/feedback"
    assert client.post(user_url, json={"rating": "up"}, headers=hdr).status_code == 400
    r = client.post(url, json={"rating": "up"}, headers=hdr)
    assert r.status_code == 200 and r.json()["rating"] == "up"

    summary = client.get("/api/metrics/summary?days=7&by=route")
    assert summary.status_code == 200, summary.text
    m = summary.json()
    assert m["runs"]["total"] == 1 and m["runs"]["completion_rate"] == 1.0
    assert m["runs"]["resolved_rate"] == 1.0 and m["feedback"]["up"] == 1
    assert m["latency_ms"]["total_p95"] is not None and m["usage"]["cost_usd"] == 0
    assert len(m["feedback"]["weekly"]) == 8 and m["feedback"]["weekly"][-1]["up"] == 1
    assert m["slice"] == {"by": "route", "rows": [m["slice"]["rows"][0]]}
    assert m["slice"]["rows"][0]["key"] == "retrieve" and m["eval"] is None
    assert client.get("/api/metrics/summary?by=nope").status_code == 422
    assert client.get("/api/metrics/summary?by=tool").json()["slice"]["by"] == "tool"

    # A 👎 replaces the 👍 (one rating per message) and un-resolves the run.
    r = client.post(url, json={"rating": "down", "comment": "  missed one  "}, headers=hdr)
    assert r.status_code == 200 and r.json()["comment"] == "missed one"
    m = client.get("/api/metrics/summary").json()
    assert (m["feedback"]["up"], m["feedback"]["down"]) == (0, 1)
    assert m["runs"]["resolved_rate"] == 0.0
    messages = client.get(f"/api/sessions/{sid}/messages").json()["messages"]
    assert messages[-1]["feedback"] == "down"
    eng = create_engine(URL.replace("postgresql://", "postgresql+psycopg://", 1))
    with eng.connect() as conn:
        types = (
            conn.execute(text("SELECT type FROM session_events WHERE session_id = :s"), {"s": sid})
            .scalars()
            .all()
        )
    eng.dispose()
    assert types.count("message.feedback") == 2
