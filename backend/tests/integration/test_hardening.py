"""M6 hardening on a real Postgres: the services' role (`notes_ai_app`) can't rewrite the audit log
or change the schema; global run slots are shared across processes; long sessions are
summarized and the verbatim window shrinks to fit the context budget."""

import asyncio
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import text

from notes_ai.cli import _app_role_login
from notes_ai.orchestrator.context import Summarizer
from notes_ai.orchestrator.recorder import DbRecorder
from notes_ai.policy.ratelimit import Limits
from notes_ai.sessions import store
from tests.integration.conftest import URL
from tests.integration.test_chat import cycling
from tests.integration.test_mcp import tweak


def app_url(password: str) -> str:
    scheme, rest = URL.split("://", 1)
    host = rest.split("@", 1)[1]
    return f"{scheme}://notes_ai_app:{password}@{host}"


async def test_app_role_is_append_only_on_audit_log(engine, make_settings):
    settings = tweak(make_settings(), app_db_password="app-secret")
    await _app_role_login(settings)
    async with await psycopg.AsyncConnection.connect(app_url("app-secret"), autocommit=True) as c:
        await c.execute("INSERT INTO audit_log (action, outcome) VALUES ('test.role', 'applied')")
        await c.execute("INSERT INTO user_prefs (key, value) VALUES ('role-test', '1')")
        await c.execute("DELETE FROM user_prefs WHERE key = 'role-test'")
        for sql in (
            "UPDATE audit_log SET outcome = 'x' WHERE action = 'test.role'",
            "DELETE FROM audit_log WHERE action = 'test.role'",
            "TRUNCATE audit_log",
            "DROP TRIGGER audit_log_no_update_delete ON audit_log",
            "CREATE TABLE sneaky (id int)",
            "ALTER TABLE chunks DROP COLUMN text",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await c.execute(sql)
        # Re-embedding DDL goes only through the owner's SECURITY DEFINER functions.
        has = await (
            await c.execute("SELECT has_function_privilege('reembed_swap()', 'EXECUTE')")
        ).fetchone()
        assert has == (True,)


async def test_global_run_slots_are_shared_across_processes(engine, make_settings):
    settings = tweak(make_settings(), max_runs_global=1, max_runs_per_client=5)
    api, mcp = Limits(settings, engine), Limits(settings, engine)  # two processes
    order: list[str] = []

    async def run(limits: Limits, name: str) -> None:
        async with limits.run_slot(None):
            order.append(f"{name}+")
            await asyncio.sleep(0.3)
            order.append(f"{name}-")

    await asyncio.gather(run(api, "a"), run(mcp, "b"))
    assert order in (["a+", "a-", "b+", "b-"], ["b+", "b-", "a+", "a-"])


async def test_long_sessions_are_summarized(engine, make_settings):
    # A budget of ~700 characters: two 300-character turns fit, more don't.
    settings = tweak(
        make_settings(), num_ctx=400, context_budget_ratio=0.5, history_turns=10,
        history_min_turns=2,
    )  # fmt: skip
    async with engine.begin() as conn:
        sid = UUID((await store.create_session(conn, None))["id"])
        for i in range(5):
            await store.add_message(conn, sid, "user", f"question {i} " + "q" * 140)
            await store.add_message(conn, sid, "assistant", f"answer {i} " + "a" * 140)
        current = await store.add_message(conn, sid, "user", "and now?", status="queued")
        run_id = UUID(int=1)
        await conn.execute(
            text("INSERT INTO runs (id, session_id, status) VALUES (:id, :s, 'running')"),
            {"id": run_id, "s": sid},
        )
    model = cycling("They discussed questions 0 to 2.")
    summarizer = Summarizer(
        engine, settings, model, "fake:utility", DbRecorder(engine), _no_retry()
    )
    plan = await summarizer.plan(sid, run_id, UUID(current["id"]))

    assert plan.summary == "They discussed questions 0 to 2."
    assert plan.history_turns == 3  # two earlier turns + the current one fit the budget
    async with engine.connect() as conn:
        session = (
            await conn.execute(
                text("SELECT summary, summary_upto_message_id FROM sessions WHERE id = :id"),
                {"id": sid},
            )
        ).one()
        messages = await store.list_messages(conn, sid)
        step = (
            await conn.execute(
                text("SELECT kind, decision FROM steps WHERE run_id = :r"), {"r": run_id}
            )
        ).one()
    assert session.summary == plan.summary
    assert str(session.summary_upto_message_id) == messages[5]["id"]  # answer 2
    assert step.kind == "summarize" and step.decision["outcome"] == "ok"

    # Nothing new fell out of the window: the next plan reuses the summary without a call.
    again = await summarizer.plan(sid, run_id, UUID(current["id"]))
    assert again.summary == plan.summary


def _no_retry():
    from notes_ai.core.retry import NO_RETRY

    return NO_RETRY


async def test_perf_measures_ttft_by_the_route_taken(engine, vault, make_settings, tmp_path):
    from notes_ai.core.config import REPO_ROOT
    from notes_ai.evals.perf import measure, p95
    from notes_ai.orchestrator.models import Models
    from tests.integration.test_chat import searcher

    (vault / "Welcome.md").write_text("# Welcome\n")
    settings = tweak(make_settings(), eval_vault_dir=str(tmp_path / "work"))
    models = Models(
        chat=cycling("Hello there."), router=cycling('{"route": "chat"}'), utility=cycling("q"),
        chat_name="fake:chat",
    )  # fmt: skip
    report = await measure(
        settings, engine, REPO_ROOT / "evals" / "perf.yaml", fixture=vault, models=models,
        searcher=searcher(engine, settings),
    )  # fmt: skip
    assert len(report.samples["chat"]) == 30 and not report.failed
    assert len(report.misrouted) == 20  # the retrieve and act questions all went to chat
    rows = {r["route"]: r for r in report.rows()}
    assert rows["chat"]["passed"] and not rows["retrieve"]["passed"]  # no samples: no pass
    assert not report.passed
    assert p95([100, 200, 300]) == 300 and p95(list(range(1, 21))) == 19
