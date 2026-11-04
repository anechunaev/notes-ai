"""`notes-ai` entrypoint: one image, one subcommand per service (ARCHITECTURE §2.1)."""

import argparse
import asyncio
import json
import sys
import time
import urllib.request
from pathlib import Path

from notes_ai.core.config import get_settings
from notes_ai.obs.logging import configure_logging

NOT_YET: dict[str, str] = {}
LIVE_URLS = {
    "api": "http://127.0.0.1:8000/api/health/live",
    "mcp": "http://127.0.0.1:8765/health/live",
}


def _serve(app: str, port: int, factory: bool = True) -> None:
    import uvicorn

    uvicorn.run(
        app,
        factory=factory,
        host="0.0.0.0",
        port=port,
        log_config=None,
        proxy_headers=True,
        forwarded_allow_ips="*",
        # SIGTERM: stop accepting, then the lifespan drains runs (Orchestrator.close).
        timeout_graceful_shutdown=int(get_settings().shutdown_grace.total_seconds()) + 5,
    )


def cmd_api(_: argparse.Namespace) -> int:
    _serve("notes_ai.api.app:create_app", 8000)
    return 0


def cmd_mcp(_: argparse.Namespace) -> int:
    _serve("notes_ai.mcp.server:create_app", 8765)
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    from notes_ai.ingest.service import run

    asyncio.run(run(get_settings(), once=args.once, allow_mass_delete=args.allow_mass_delete))
    return 0


async def _search(args: argparse.Namespace) -> int:
    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.policy.scope import Scope
    from notes_ai.rag.search import Searcher, SearchFilters

    settings = get_settings()
    searcher = Searcher.from_settings(get_engine(), settings)
    scope = Scope(tuple(args.allow or ["**"]), tuple(args.deny or []))
    filters = SearchFilters(folder=args.folder, tags=tuple(args.tag or []))
    try:
        result = await searcher.search(" ".join(args.query), scope, filters, k=args.k)
    finally:
        await searcher.aclose()
        await dispose_engine()
    if args.json:
        out = {
            "chunks": [c.to_dict() for c in result.chunks],
            "degraded": result.degraded,
            "timings_ms": result.timings_ms,
            "candidates": result.candidates,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if result.degraded:
        print(f"degraded: {', '.join(result.degraded)}", file=sys.stderr)
    if not result.chunks:
        print("no results", file=sys.stderr)
    for n, c in enumerate(result.chunks, start=1):
        heading = " > ".join(c.heading_path)
        snippet = " ".join(c.text.split())[:160]
        print(f"[{n}] {c.path}#{heading} (L{c.line_start}–L{c.line_end})  score={c.score:.4f}")
        print(f"    {snippet}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    return asyncio.run(_search(args))


async def _eval(args: argparse.Namespace) -> int:
    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.evals.retrieval import load_cases, run_retrieval
    from notes_ai.rag.search import Searcher

    settings = get_settings()
    cases = load_cases(Path(args.cases))
    if not cases:
        print(f"no retrieval cases in {args.cases}", file=sys.stderr)
        return 2
    if args.wait_deps and not await _wait_for_models(settings, args.wait_deps):
        print("embedder/reranker not ready; measuring in degraded mode", file=sys.stderr)
    searcher = Searcher.from_settings(get_engine(), settings)
    try:
        report = await run_retrieval(searcher, cases, args.k)
    finally:
        await searcher.aclose()
        await dispose_engine()
    if args.verbose:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        for r in report["results"]:
            if r["recall"] < 1 or r["leaked"]:
                print(
                    f"{r['id']}: recall={r['recall']:.2f} missed={r['missed']} leaked={r['leaked']}"
                )
        print(json.dumps(report["summary"], indent=2))
    summary = report["summary"]
    if not settings.rerank_enabled:
        # The recall gate was set with reranking; a run without it isn't a valid gate.
        summary["degraded"] = sorted({*summary["degraded"], "rerank (disabled)"})
    if summary["degraded"] and not args.allow_degraded:
        print(f"degraded run ({', '.join(summary['degraded'])}): not a valid gate", file=sys.stderr)
        return 1
    return 0 if summary["passed"] else 1


async def _wait_for_models(settings, timeout_s: float, chat: bool = False) -> bool:
    """The reranker downloads its model on first start; don't measure before it's up. With
    `chat`, the chat and judge models must be pulled too."""
    import httpx

    from notes_ai.health import check_ollama_model, check_rerank

    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(timeout=5) as client:
        while True:
            try:
                embed = await check_ollama_model(
                    client, settings.embed_base_url, settings.embed_model
                )
                if chat:
                    for model in {settings.chat_model, settings.judge_model}:
                        llm = await check_ollama_model(client, settings.llm_base_url, model)
                        if llm.status != "ok":
                            embed = llm
                if not settings.rerank_enabled:
                    if embed.status == "ok":
                        return True
                else:
                    rerank = await check_rerank(client, settings.rerank_url)
                    if embed.status == rerank.status == "ok":
                        return True
            except Exception:  # not up yet
                pass
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(5)


async def _eval_full(args: argparse.Namespace) -> int:
    """The full runner (§3.2): agent cases, judges, eval_runs records, gates vs the baseline."""
    from uuid import UUID

    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.evals import runner as ev
    from notes_ai.evals.cases import SCENARIOS, CaseFileError, load_cases

    settings = get_settings()
    engine = get_engine()
    try:
        if args.promote:
            await ev.promote(engine, UUID(args.promote))
            print(f"eval run {args.promote} is now the baseline")
            return 0
        scenarios = SCENARIOS if args.suite == "all" else (args.suite,)
        try:
            cases = load_cases(Path(args.cases), scenarios)
        except CaseFileError as exc:
            print(f"bad case file: {exc}", file=sys.stderr)
            return 2
        if args.case:
            cases = [c for c in cases if c.id in set(args.case)]
        if not cases:
            print(f"no {args.suite} cases in {args.cases}", file=sys.stderr)
            return 2
        overrides = dict(kv.split("=", 1) for kv in args.set or [])
        if args.wait_deps and not await _wait_for_models(settings, args.wait_deps, chat=True):
            print("models not ready; measuring in degraded mode", file=sys.stderr)

        def progress(o: "ev.CaseOutcome") -> None:
            if args.json:
                return
            failed = [k for k, v in o.passed.items() if v is False]
            mark = "✗" if failed else "✓"
            extra = f"  failed: {', '.join(failed)}" if failed else ""
            print(f"{mark} {o.case.id}{extra}", file=sys.stderr, flush=True)

        try:
            runner = ev.Runner(
                settings, engine, fixture=settings.vault_root, overrides=overrides,
                on_case=progress,
            )  # fmt: skip
        except ValueError as exc:
            print(f"--set: {exc}", file=sys.stderr)
            return 2
        baseline = None if args.baseline in (None, "none") else UUID(args.baseline)
        report = await runner.run(
            cases,
            suites=list(scenarios),
            baseline_id=baseline,
            use_baseline=args.baseline != "none",
            save_baseline=args.save_baseline,
        )
    finally:
        await dispose_engine()
    if args.json:
        out = {**report.summary(), "gates": [g.to_dict() for g in report.gates]}
        if args.verbose:
            out["results"] = [
                {"id": o.case.id, "metrics": o.metrics, "passed": o.passed, "details": o.details}
                for o in report.cases
            ]
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    else:
        if args.verbose:
            for o in report.cases:
                if any(v is False for v in o.passed.values()):
                    print(json.dumps({"id": o.case.id, **o.details}, ensure_ascii=False,
                                     default=str))  # fmt: skip
        print(_gate_table(report))
    if report.degraded and not args.allow_degraded:
        print(f"degraded run ({', '.join(report.degraded)}): not a valid gate", file=sys.stderr)
        return 1
    return 0 if report.passed else 1


def _gate_table(report) -> str:
    def fmt(v: float | None) -> str:
        return "—" if v is None else f"{v:.3f}" if abs(v) < 100 else f"{v:.0f}"

    rows = [f"{'metric':<24} {'value':>9} {'gate':>7} {'baseline':>9}  result"]
    for g in report.gates:
        result = "ok" if g.passed and not g.warning else ("WARN " if g.warning else "FAIL ")
        if g.reason and (g.warning or not g.passed):
            result += g.reason
        gate_s = "track" if g.threshold is None else f"{g.threshold:g}"
        rows.append(f"{g.metric:<24} {fmt(g.value):>9} {gate_s:>7} {fmt(g.baseline):>9}  {result}")
    base = f" vs baseline {report.baseline_id}" if report.baseline_id else " (no baseline)"
    verdict = "PASSED" if report.passed else "FAILED"
    rows.append(f"eval run {report.id}{base}: {verdict}")
    return "\n".join(rows)


def cmd_eval(args: argparse.Namespace) -> int:
    if args.suite == "retrieval" and not (args.promote or args.case or args.set):
        # The M1 gate (recall@8 ≥ 0.8 over the retrieval subset), unchanged.
        return asyncio.run(_eval(args))
    return asyncio.run(_eval_full(args))


async def _report(args: argparse.Namespace) -> int:
    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.evals import report as rp

    settings = get_settings()
    try:
        async with get_engine().connect() as conn:
            data = await rp.failures(conn, args.days, settings.public_web_url)
    finally:
        await dispose_engine()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print(rp.render(data))
    if args.draft_cases:
        path = rp.draft_cases(data, Path(args.draft_cases))
        print(f"drafts: {path}" if path else "no runs to draft cases from", file=sys.stderr)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    return asyncio.run(_report(args))


def cmd_migrate(args: argparse.Namespace) -> int:
    from alembic import command
    from alembic.config import Config

    from notes_ai.health import BACKEND_DIR
    from notes_ai.orchestrator.runtime import setup_checkpointer

    settings = get_settings()
    command.upgrade(Config(BACKEND_DIR / "alembic.ini"), args.revision)
    # LangGraph owns its checkpoint DDL; its setup() is idempotent and versioned.
    asyncio.run(setup_checkpointer(settings))
    asyncio.run(_app_role_login(settings))
    return 0


async def _app_role_login(settings) -> None:
    """Give the services' role (migration 0008) LOGIN with the `app_db_password` secret, and
    its privileges on tables created outside Alembic (the checkpoint tables)."""
    import psycopg
    from psycopg import sql

    async with await psycopg.AsyncConnection.connect(settings.psycopg_dsn, autocommit=True) as conn:
        exists = await (
            await conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (settings.app_db_user,))
        ).fetchone()
        if not exists:
            return
        role = sql.Identifier(settings.app_db_user)
        await conn.execute(
            sql.SQL(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}"
            ).format(role)
        )
        await conn.execute(
            sql.SQL("REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM {}").format(role)
        )
        if settings.app_db_password is None:
            print(f"app_db_password not set: {settings.app_db_user} can't log in", file=sys.stderr)
            return
        await conn.execute(
            sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                role, sql.Literal(settings.app_db_password.get_secret_value())
            )
        )


async def _retention(_: argparse.Namespace) -> int:
    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.orchestrator.retention import Retention
    from notes_ai.vault.fs import VaultFS

    settings = get_settings()
    vault = VaultFS(settings.vault_root, settings.exclude_globs, settings.max_note_bytes)
    try:
        counts = await Retention(get_engine(), vault, settings).run_once()
    finally:
        await dispose_engine()
    if counts is None:
        print("another process is running retention", file=sys.stderr)
        return 1
    print(json.dumps(counts))
    return 0


async def _perf(args: argparse.Namespace) -> int:
    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.evals.perf import measure

    settings = get_settings()
    if args.wait_deps and not await _wait_for_models(settings, args.wait_deps, chat=True):
        print("models not ready", file=sys.stderr)
        return 2
    try:
        report = await measure(
            settings, get_engine(), Path(args.cases), fixture=settings.vault_root,
            repeat=args.repeat,
        )  # fmt: skip
    finally:
        await dispose_engine()
    if args.json:
        print(
            json.dumps(
                {
                    "rows": report.rows(),
                    "failed": report.failed,
                    "misrouted": report.misrouted,
                    "passed": report.passed,
                },
                indent=2,
            )
        )
    else:
        print(report.render())
    return 0 if report.passed else 1


def cmd_perf(args: argparse.Namespace) -> int:
    return asyncio.run(_perf(args))


def cmd_retention(args: argparse.Namespace) -> int:
    return asyncio.run(_retention(args))


async def _ask(args: argparse.Namespace) -> int:
    """Run one chat turn headless, as the web client (or the local owner before setup)."""
    from uuid import UUID

    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.orchestrator.runtime import runtime
    from notes_ai.orchestrator.waiting import wait_for_run
    from notes_ai.policy.clients import Client, web_client
    from notes_ai.sessions import store
    from notes_ai.tools import approvals

    settings = get_settings()
    engine = get_engine()
    _stop_on_sigterm()
    try:
        async with runtime(settings, engine) as rt:
            async with engine.begin() as conn:
                client = await web_client(conn) or Client.local_owner()
                if args.session:
                    session_id = UUID(args.session)
                else:
                    session_id = UUID((await store.create_session(conn, client.id))["id"])
            sub = rt.bus.subscribe(session_id)
            submitted = await rt.orchestrator.submit(session_id, client, " ".join(args.question))
            message_id = submitted.message["id"]

            async def show(event: dict) -> None:
                if args.json:
                    return
                payload = event.get("payload") or {}
                if event["type"] == "message.delta":
                    print(payload["delta"], end="", flush=True)
                elif event["type"] == "message.reset":
                    print("\n[restarting the answer]", flush=True)
                elif event["type"] == "tool.started":
                    print(f"[{payload.get('tool')}]", file=sys.stderr, flush=True)

            end = await wait_for_run(sub, message_id=message_id, on_event=show)
            status, answer_id, waiting = end.status, end.answer_id, end.approval_id
            async with engine.connect() as conn:
                messages = await store.list_messages(conn, session_id)
                approval = await approvals.get(conn, UUID(waiting)) if waiting else None
            answer = next((m for m in messages if m["id"] == answer_id), None)
            ours = next((m for m in messages if m["id"] == message_id), None)
    finally:
        await dispose_engine()
    if args.json:
        print(
            json.dumps(
                {
                    "session_id": str(session_id),
                    "question": ours,
                    "answer": answer,
                    "waiting_approval": approvals.to_dict(approval) if approval else None,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    elif approval is not None:
        preview = approval.preview or {}
        target = preview.get("path", "")
        if preview.get("new_path"):
            target += f" → {preview['new_path']}"
        print(f"\nwaiting for approval {approval.id}: {approval.tool} {target}")
        print("approve or reject it in the web UI", file=sys.stderr)
        print(f"session: {session_id}", file=sys.stderr)
    elif answer is not None:
        print()
        for c in answer.get("citations") or []:
            heading = " > ".join(c["heading_path"])
            print(f"[{c['n']}] {c['path']}#{heading} (L{c['line_start']}–L{c['line_end']})")
        flags = [k for k, v in (answer.get("meta") or {}).items() if v is True]
        if flags:
            print(f"flags: {', '.join(flags)}", file=sys.stderr)
        print(f"session: {session_id}", file=sys.stderr)
    return 0 if status in ("completed", "waiting_approval") else 1


def _stop_on_sigterm() -> None:
    """SIGTERM cancels the main task like Ctrl-C does, so the runtime closes gracefully (the
    run is left `interrupted` and the api process resumes it)."""
    import signal

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is not None:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)


def cmd_ask(args: argparse.Namespace) -> int:
    try:
        return asyncio.run(_ask(args))
    except (asyncio.CancelledError, KeyboardInterrupt):
        print("\ninterrupted; the run will be resumed by the api", file=sys.stderr)
        return 130


async def _admin(args: argparse.Namespace) -> int:
    """Client and token admin from inside the container (operator access, no web login)."""
    from uuid import UUID

    from notes_ai.core.db import dispose_engine, get_engine
    from notes_ai.core.errors import NotesAIError
    from notes_ai.policy import clients

    overrides = {"modify": args.modify} if getattr(args, "modify", None) else None
    try:
        async with get_engine().begin() as conn:
            if args.action == "list":
                rows = await clients.list_clients(conn, include_revoked=args.all)
                if args.json:
                    print(json.dumps(rows, indent=2))
                for c in [] if args.json else rows:
                    state = f"revoked {c['revoked_at'][:10]}" if c["revoked_at"] else "active"
                    print(
                        f"{c['id']}  {c['kind']:4}  {c['name']}  [{','.join(c['scopes'])}]  {state}"
                    )
                    print(f"    allow={c['path_allow']} deny={c['path_deny']} "
                          f"policy={c['policy_overrides']}")  # fmt: skip
                return 0
            if args.action == "create":
                row, token = await clients.create_client(
                    conn,
                    name=args.name,
                    scopes=args.scope or ["read", "sessions"],
                    path_allow=args.allow,
                    path_deny=args.deny,
                    policy_overrides=overrides,
                )
                print(json.dumps({"client": row, "token": token}, indent=2) if args.json else token)
                print(f"client {row['id']} created; the token is shown only once", file=sys.stderr)
                return 0
            if args.action == "update":
                row = await clients.update_client(
                    conn,
                    UUID(args.id),
                    name=args.name,
                    scopes=args.scope,
                    path_allow=args.allow,
                    path_deny=args.deny,
                    policy_overrides=overrides,
                )
            else:
                row = await clients.revoke_client(conn, UUID(args.id))
            print(json.dumps(row, indent=2))
            return 0
    except NotesAIError as exc:
        print(f"{exc.code.value}: {exc.message}", file=sys.stderr)
        return 1
    finally:
        await dispose_engine()


def cmd_admin(args: argparse.Namespace) -> int:
    return asyncio.run(_admin(args))


def cmd_healthcheck(args: argparse.Namespace) -> int:
    """Container healthcheck without curl: liveness URL for servers, heartbeat age for ingest."""
    if args.service == "ingest":
        settings = get_settings()
        hb = settings.ingest_heartbeat_file
        max_age = settings.ingest_heartbeat_interval.total_seconds() * 3
        return 0 if hb.exists() and time.time() - hb.stat().st_mtime < max_age else 1
    try:
        with urllib.request.urlopen(LIVE_URLS[args.service], timeout=3) as resp:
            return 0 if resp.status == 200 else 1
    except OSError:
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="notes-ai")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("api", help="FastAPI server on :8000").set_defaults(func=cmd_api)
    sub.add_parser("mcp", help="FastMCP streamable HTTP on :8765").set_defaults(func=cmd_mcp)
    p = sub.add_parser("ingest", help="watcher + indexing worker")
    p.add_argument("--once", action="store_true", help="reconcile, drain the queue and exit")
    p.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="apply deletes even when more than mass_delete_ratio of notes vanished",
    )
    p.set_defaults(func=cmd_ingest)
    p = sub.add_parser("search", help="hybrid search over the index")
    p.add_argument("query", nargs="+")
    p.add_argument("-k", "--k", type=int, default=None, help="results (default retrieval_k)")
    p.add_argument("--folder", help="only notes under this folder")
    p.add_argument("--tag", action="append", help="only notes with this tag (repeatable)")
    p.add_argument("--allow", action="append", help="scope allow glob (repeatable)")
    p.add_argument("--deny", action="append", help="scope deny glob (repeatable)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_search)
    p = sub.add_parser("ask", help="ask the chat agent one question (streams the answer)")
    p.add_argument("question", nargs="+")
    p.add_argument("--session", help="continue this session id (default: a new session)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ask)
    p = sub.add_parser("eval", help="run eval suites and gate on the metrics (§3.2)")
    p.add_argument(
        "--suite", default="retrieval", choices=["retrieval", "answer", "act", "safety", "all"]
    )
    p.add_argument("--case", action="append", help="run only this case id (repeatable)")
    p.add_argument(
        "--set",
        action="append",
        metavar="KEY=VALUE",
        help="override a setting for this run, e.g. retrieval_k=4 (recorded on the run)",
    )
    p.add_argument("--baseline", help="eval run id to compare to, or 'none' (default: baseline)")
    p.add_argument("--save-baseline", action="store_true", help="make this run the baseline")
    p.add_argument("--promote", metavar="RUN_ID", help="make an earlier run the baseline, exit")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cases", default=str(_default_cases_dir()))
    p.add_argument("-k", "--k", type=int, default=8)
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument(
        "--wait-deps", type=float, default=0, help="wait up to N s for embedder and reranker"
    )
    p.add_argument(
        "--allow-degraded", action="store_true", help="don't fail when embed/rerank were down"
    )
    p.set_defaults(func=cmd_eval)
    p = sub.add_parser("report", help="failure review: failed runs, 👎, rejections, undos (§3.3)")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--json", action="store_true")
    p.add_argument("--draft-cases", metavar="DIR", help="write case skeletons to curate")
    p.set_defaults(func=cmd_report)
    p = sub.add_parser("perf", help="p95 time to first token per route vs targets (§5.1)")
    p.add_argument("--cases", default=str(_default_cases_dir().parent / "perf.yaml"))
    p.add_argument("--repeat", type=int, default=1, help="ask every question N times")
    p.add_argument("--wait-deps", type=float, default=900, help="wait up to N s for the models")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_perf)
    p = sub.add_parser("retention", help="run the retention jobs once (trash, versions, steps)")
    p.add_argument("--once", action="store_true", help="(the only mode; for symmetry)")
    p.set_defaults(func=cmd_retention)
    p = sub.add_parser("migrate", help="alembic upgrade")
    p.add_argument("revision", nargs="?", default="head")
    p.set_defaults(func=cmd_migrate)
    _admin_parser(sub)
    p = sub.add_parser("healthcheck", help="container healthcheck")
    p.add_argument("service", choices=["api", "mcp", "ingest"])
    p.set_defaults(func=cmd_healthcheck)
    for name, milestone in NOT_YET.items():
        p = sub.add_parser(name, help=f"not implemented yet ({milestone})")
        p.add_argument("rest", nargs=argparse.REMAINDER)
        p.set_defaults(func=lambda a, m=milestone: _not_yet(a.command, m))

    args = parser.parse_args(argv)
    if args.command != "healthcheck":
        configure_logging(service=args.command, level=get_settings().log_level)
    if args.command in ("api", "mcp", "ingest"):
        from notes_ai.obs.tracing import configure_tracing

        configure_tracing(args.command, get_settings())
    return args.func(args)


def _admin_parser(sub) -> None:
    from notes_ai.policy.clients import ALL_SCOPES

    p = sub.add_parser("admin", help="admin tasks: MCP clients and tokens")
    what = p.add_subparsers(dest="what", required=True)
    c = what.add_parser("clients", help="list, create, update or revoke clients")
    actions = c.add_subparsers(dest="action", required=True)
    a = actions.add_parser("list")
    a.add_argument("--all", action="store_true", help="include revoked clients")
    a.add_argument("--json", action="store_true")
    for name in ("create", "update"):
        a = actions.add_parser(name)
        if name == "update":
            a.add_argument("id")
            a.add_argument("--name")
        else:
            a.add_argument("--name", required=True)
            a.add_argument("--json", action="store_true")
        a.add_argument(
            "--scope",
            action="append",
            choices=ALL_SCOPES,
            help="repeatable (default read,sessions)",
        )
        a.add_argument("--allow", action="append", help="path allow glob (repeatable, default **)")
        a.add_argument("--deny", action="append", help="path deny glob (repeatable)")
        a.add_argument("--modify", choices=["auto", "approve"], help="approval policy for edits")
    a = actions.add_parser("revoke")
    a.add_argument("id")
    p.set_defaults(func=cmd_admin)


def _default_cases_dir() -> Path:
    from notes_ai.core.config import REPO_ROOT

    return REPO_ROOT / "evals" / "cases"


def _not_yet(command: str, milestone: str) -> int:
    print(f"notes-ai {command}: not implemented yet (planned for {milestone})", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
