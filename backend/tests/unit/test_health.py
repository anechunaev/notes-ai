import httpx
import pytest
import respx

from notes_ai.health import CheckResult, check_ollama_model, check_vault, run_checks

OLLAMA = "http://ollama.test:11434"


async def ok():
    return CheckResult("ok")


async def boom():
    raise ConnectionError("refused")


@respx.mock
async def test_ollama_model_present_and_missing():
    respx.get(f"{OLLAMA}/api/tags").respond(
        json={
            "models": [
                {"name": "gpt-oss:20b", "model": "gpt-oss:20b"},
                {"name": "bge-m3:latest", "model": "bge-m3:latest"},
            ]
        }
    )
    async with httpx.AsyncClient() as client:
        assert (await check_ollama_model(client, OLLAMA, "gpt-oss:20b")).status == "ok"
        assert (await check_ollama_model(client, OLLAMA, "bge-m3")).status == "ok"
        missing = await check_ollama_model(client, OLLAMA, "nope")
    assert missing.status == "degraded"
    assert missing.detail["reachable"] is True and missing.detail["model_present"] is False


async def test_overall_status_rules():
    report = await run_checks({"db": ok, "llm": ok}, 1)
    assert report["status"] == "ok"

    report = await run_checks({"db": ok, "rerank": boom}, 1)
    assert report["status"] == "degraded"
    assert report["checks"]["rerank"]["status"] == "down"
    assert "refused" in report["checks"]["rerank"]["error"]

    report = await run_checks({"db": boom, "llm": ok}, 1)
    assert report["status"] == "down"


async def test_check_timeout():
    import asyncio

    async def slow():
        await asyncio.sleep(5)
        return CheckResult("ok")

    report = await run_checks({"db": ok, "llm": slow}, 0.05)
    assert report["checks"]["llm"]["status"] == "down"
    assert "timeout" in report["checks"]["llm"]["error"]


@pytest.mark.parametrize("mode", ["ro", "rw"])
async def test_vault(tmp_path, mode):
    assert (await check_vault(tmp_path, mode)).status == "ok"
    assert (await check_vault(tmp_path / "missing", mode)).status == "down"


async def test_api_health_endpoint(monkeypatch):
    from notes_ai.api import health as api_health
    from notes_ai.api.app import create_app

    async def fake_report(settings, vault_mode):
        return {"status": "down", "checks": {}}

    monkeypatch.setattr(api_health, "health_report", fake_report)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        resp = await client.get("/api/health")
        assert resp.status_code == 503
        assert "x-request-id" in resp.headers
        assert (await client.get("/api/health/live")).json() == {"status": "ok"}


async def test_rerank_disabled_reports_ok_without_calling():
    from notes_ai.core.config import Settings
    from notes_ai.health import default_checks

    settings = Settings(rerank_enabled=False, rerank_url="http://unreachable.invalid:1")
    async with httpx.AsyncClient() as client:
        result = await default_checks(settings, client, "ro")["rerank"]()
    assert result.status == "ok" and result.detail == {"disabled": True}
