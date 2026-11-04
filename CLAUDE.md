# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project state

**M0 (skeleton), M1 (ingestion + hybrid search), M2 (read-only chat), M3 (writes, approvals, versions, trash), M4 (MCP, shared live sessions), M5 (observability and evals) and M6 (hardening) are done.** M1 added `vault/` (path guard, read-side `VaultFS`), `ingest/`, `rag/`, `policy/scope.py`, the fixture vault and the retrieval eval suite. M2 added:
- `agent/`: the LangGraph graph `route → [retrieve] → respond → cite_check`, the versioned prompts in `agent/prompts/*.md`, and the deterministic `cite_check`.
- `orchestrator/`: the run queue/lifecycle (`runs.py`), models, the step recorder, and `runtime.py`, which wires everything for api, CLI and later MCP.
- `sessions/`: the store and the LISTEN/NOTIFY event bus.
- `policy/clients.py`.
- `api/`: auth (argon2id, cookie + CSRF), the Host/Origin guard, the sessions/notes routers and the WS hub.
- The Vue chat UI (`web/src/views/ChatView.vue`, `components/NotePanel.vue`).

After M2, folders became projects: a note's folder is in its chunk prefix, `ingest/folders.py` keeps an LLM summary per folder (`folders` table, `folder` jobs), and `rag/folders.py` expands search results with the sibling notes of matched project folders. The agent then groups the evidence by folder.

M3 added:
- `tools/`: the read and write tools (`write.py` prepare/apply, undo, audit), `approvals.py`, `registry.py` (schemas for `bind_tools`), and `runner.py` (the agent's tool executor: limits, read-before-edit, recording).
- `policy/check.py`: the tier/scope/override decision. Destructive is always `approve`.
- The VaultFS write side: atomic, no-clobber, trash under `.notes-ai/`.
- Graph nodes `act ⇄ tools → approval (interrupt) → resolve`.
- Parked `waiting_approval` runs and `Orchestrator.decide` in `orchestrator/runs.py`.
- `api/approvals.py`, `api/changes.py`.
- The web approval cards with a diff viewer, undo chips, the Activity view and the pending badge.

M4 added:
- `mcp/`: `server.py` (FastMCP app: registry tools 1:1 as `RegistryTool`s, `ask_notes`, `resolve_approval`, `get_approval`, `get_run`, `list_sessions`, `note://` resource, elicitation as a multi-round-trip ask on 2026-07-28 connections) and `auth.py` (bearer token verifier, `current_client()`). The MCP process builds the same `runtime()` as the api.
- Raw gated MCP writes: approval with `run_id` NULL in the client's `tools` session (`sessions.kind`), applied by whoever decides it (`Orchestrator.decide` → `apply_runless`).
- `policy/clients.py` token admin (`create_client` … `client_by_token`), `policy/ratelimit.py` (buckets + run slots, on `Runtime.limits`), `api/clients.py`, `notes-ai admin clients …`.
- `orchestrator/waiting.py` (`wait_for_run`, shared by `notes-ai ask` and `ask_notes`).
- Event bus feed (`subscribe_all`, WS `watch`) and cross-process transient deltas (`NOTIFY session_transient`).
- Web: Settings view (clients/tokens), live session list from the feed.

M5 added:
- Complete step records: `Step` in `orchestrator/recorder.py` carries model, TTFT, GPU-seconds (Ollama durations) and cost (`obs/costs.py` over `config/prices.yaml`); a `rerank` step per retrieval; `attempt` on retries; `runs` sum their steps and get `resolved` (undo and 👎 flip it).
- `obs/tracing.py` (OTLP to Phoenix when `OTEL_EXPORTER_OTLP_ENDPOINT` is set), `obs/metrics.py` (online metrics SQL), `api/feedback.py`, `api/metrics.py`, the web Metrics view and 👍/👎 on answers.
- `evals/`: `cases.py` (strict case schema), `metrics.py` (deterministic metrics, vault assertions, safety), `judges.py` + `evals/prompts/*.md`, `gate.py` (thresholds + baseline regression), `runner.py`, `report.py`. Migration `0007`. The fixture vault has 150 notes and `evals/cases/` 83 cases.

M6 added:
- `core/retry.py` (full-jitter retries for retryable errors only; `stream_with_deadlines`): first-token/total deadlines and retry-before-first-token in `llm_stream` (`agent/graph.py`), then `Models.fallback`; route/rewrite under `router_timeout`; read tools and `prepare` under `tool_timeout` (shielded `apply`, never retried).
- `obs/degraded.py`: `service_state['degraded.<dep>']` + `NOTIFY system_events` → transient `system.degraded` to every socket; `/health` has `degraded`; web banner (`stores/system.ts`, `App.vue`).
- Shutdown/resume in `orchestrator/runs.py`: `drain` flag checked at every node start (`RunDrained`), `interrupted` status, `_recover` resumes once (`runs.resumes`) from the checkpoint; replayed writes are deduped by `note_versions.args_hash` (`write.replayed`). The sweep kicks orphaned and decided-but-stranded runs.
- `orchestrator/context.py` (session summary + context budget), `orchestrator/retention.py` (`notes-ai retention --once`), `ingest/reembed.py` (shadow column, `reembed_*` SECURITY DEFINER functions, `index.embedding` active model for queries), cross-process `max_runs_global` slots, `Retry-After`.
- Migration `0008`, the `notes_ai_app` role (services) vs the owner (`migrate` only), `deploy/secrets/app_db_password.txt`, hardened compose (internal `backend` network, `init`, `pids_limit`, log caps).
- `evals/perf.py` + `evals/perf.yaml` (`make perf`), `scripts/chaos.sh` (`make chaos`, `CHAOS_PROJECT=eval` for the eval project).

All milestones (M0–M6) are done.

`ARCHITECTURE.md` is the source of truth. Implementation tasks are derived from its milestones (§7.2, M0–M6), and each milestone has acceptance criteria. Build milestones in order. When a design decision changes during implementation, update `ARCHITECTURE.md` in the same change.

## Commands

Run from the repo root. Compose always needs `--env-file .env -f deploy/docker-compose.yml`, so prefer the Makefile:
- `make init`: creates `.env` from `.env.example` (with your UID/GID) and `deploy/secrets/db_password.txt`. Set `NOTES_DIR` in `.env`.
- `make up` / `make down` / `make ps` / `make logs`: the stack (`make up-obs` adds Phoenix). The reranker runs on the GPU host (`deploy/gpu-reranker/`, `RERANK_URL=http://192.168.0.50:8080`); the local CPU one is opt-in with `COMPOSE_PROFILES=rerank-local` and is too slow for the 5 s budget (~1.9 s per pair). `RERANK_ENABLED=false` turns reranking off (RRF order, not reported as degraded). The local `.env` currently sets it off because the GPU host can't keep the chat model and the reranker in VRAM together. `make eval-retrieval` fails while it's off.
- `curl -s http://127.0.0.1:5173/api/health`: the per-dependency report (db, llm, embed, rerank, vault, ingest_lag). The MCP service also serves `http://127.0.0.1:8765/health`, and MCP itself is at `/mcp`.
- `make lint`: ruff (backend) + vue-tsc/tsc (web). `make fmt`: ruff fix + format.
- `make test-unit`, or `cd backend && uv run pytest tests/unit/test_config.py::test_yaml_below_env` for a single test.
- `make test-integration`: needs `TEST_DATABASE_URL` pointing at a scratch pgvector DB (it migrates up and down), e.g. `docker run -d --rm -p 127.0.0.1:55432:5432 -e POSTGRES_USER=notes_ai -e POSTGRES_PASSWORD=test pgvector/pgvector:pg17`.
- New migration: add `backend/alembic/versions/NNNN_<slug>.py` with hand-written SQL (there's no ORM metadata, so no autogenerate). Apply it with `make migrate`.
- Web dev: `cd web && npm run dev` (Vite on :5173, proxies `/api` and `/ws` to `API_URL`, default `http://127.0.0.1:8000`). Backend locally: `cd backend && uv run notes-ai api`.
- Ask the agent headless: `docker compose --env-file .env -f deploy/docker-compose.yml exec api notes-ai ask "<q>" [--session ID] [--json]` (streams the answer, prints citations). It runs as the web client, or as the local owner before `/auth/setup`.
- Search: `make search Q="video game ideas"` (dev stack), or `cd backend && uv run notes-ai search "<q>" [--folder F] [--tag T] [--deny 'Private/**'] [--json]`.
- Index once and exit: `notes-ai ingest --once` (add `--allow-mass-delete` to apply deletes held by the mass-delete guard).
- `make eval-retrieval`: indexes `evals/fixtures/vault` in the separate `notes-ai-eval` project and gates on recall@8 ≥ 0.8 (`evals/cases/retrieval.yaml`). Needs `bge-m3` pulled in Ollama and the reranker at `RERANK_URL`; a degraded run (rerank/embed down or timed out) fails.
- `make eval`: the full runner (all 83 cases through the real agent and `judge_model`, about an hour on gpt-oss:20b). It records `eval_runs`/`eval_results` in the eval project's DB and gates against the baseline. Flags go through `EVAL_ARGS`, e.g. `make eval EVAL_ARGS="--suite act --case act-move-note"`, `--set retrieval_k=2` (an injected regression, recorded as an override), `--save-baseline`, `--allow-degraded` (needed while the reranker is off). `make eval-baseline RUN=<id>` promotes a run. The fixture is mounted read-only; agent cases run on a per-case copy in `/tmp`.
- `make chaos`: the M6 chaos check against the running dev stack (`CHAOS_PROJECT=eval ./scripts/chaos.sh` for the eval project, which doesn't touch your notes DB). It recreates the api container with dead `RERANK_URL`/`EMBED_BASE_URL`/`LLM_BASE_URL`, then SIGTERMs and SIGKILLs a `notes-ai ask` mid-run and waits for the api to resume it; it restores the api at the end.
- `make perf [PERF_ARGS=--repeat 2]`: p95 TTFT per route on the eval project vs `evals/perf.yaml` (chat 3 s, retrieve 6 s, act 8 s). Runs are binned by the route actually taken.
- `make retention`: run the retention jobs once (they run hourly in api/mcp under an advisory lock).
- `make report [DAYS=7]`: the failure review of the dev stack (`notes-ai report --json`, `--draft-cases DIR` for case skeletons).
- Write/approval tests script a tool-calling fake model (`ToolChat` in `tests/unit/test_act_graph.py`, whose `bind_tools` returns itself). `audit_log` is append-only and can't be truncated between tests, so filter it by session, run or client.
- Services connect as `notes_ai_app` (no DDL, `audit_log` INSERT-only). Anything needing DDL at runtime must be a SECURITY DEFINER function in a migration (see `reembed_*` in `0008`). `make init` creates `deploy/secrets/app_db_password.txt`; an existing checkout needs `make init` once before `make up`.
- `runtime(..., background=True)` (api/mcp with real models) also starts retention and (api) prewarm; tests pass `models=` so background tasks stay off. A test that leaves a `waiting_approval` run with a decided approval, or a `running` run, gets it resumed by the next `runtime()`'s startup sweep: retire such rows explicitly.
- Integration tests use a fake bag-of-words embedder (`tests/integration/conftest.py`), so they need Postgres but not Ollama. Chat tests use LangChain's `GenericFakeChatModel` (`tests/unit/test_graph.py`, `tests/integration/test_chat.py`, `test_api_chat.py`), and `create_app(models=..., searcher=...)` runs the real app with fakes.
- `notes-ai migrate` also creates the LangGraph checkpoint tables (`AsyncPostgresSaver.setup()`). Tests call `setup_checkpointer` themselves.
- MCP tokens: `docker compose --env-file .env -f deploy/docker-compose.yml exec api notes-ai admin clients create --name claude-code --scope read --scope create --scope sessions` prints the token once (or use Settings in the web UI). Connect: `claude mcp add --transport http notes-ai http://127.0.0.1:8765/mcp --header "Authorization: Bearer <token>"`.
- MCP tests (`tests/integration/test_mcp.py`) serve the app with uvicorn on a free port and call it with `fastmcp.Client(url, auth=token)`; a second `runtime()` in the test plays the api process. Settings copies for tests go through `tweak()` (validated), not `model_copy`. FastMCP elicitation on 2026-07-28 connections can't be server-initiated: use the `InputRequiredResult` round trip (`prompt()` in `mcp/server.py`).
- Eval runner tests (`tests/integration/test_evals.py`) script the agent with `ToolChat` and the judges with `Judge(lambda schema: cycling(json))`. Models are shared across cases, so the script lists replies in case order (retrieval cases first, they use no model). New eval tables go in `EVAL_TABLES` in the conftest.

Config precedence: env > `.env` > Docker secrets (`/run/secrets/<field>`) > `config/notes-ai.yaml` (path from `NOTES_AI_CONFIG`) > defaults in `backend/notes_ai/core/config.py`.

## Big-picture architecture

Services (Docker Compose): `web` (Node, serves the Vue SPA and proxies `/api` and `/ws`), `api` (FastAPI, which also hosts the orchestrator and LangGraph agent), `mcp` (FastMCP, streamable HTTP), `ingest` (watcher + indexing worker), `db` (Postgres 17 + pgvector), and optional `phoenix`. Ollama and the reranker (HF TEI, `bge-reranker-v2-m3`) are external on the GPU host (dev: `http://192.168.0.50:11434` with `gpt-oss:20b` and `bge-m3`; reranker on `:8080`). The notes directory is bind-mounted at `/vault`: `ro` for `ingest`, `rw` for `api` and `mcp`.

All Python services share one package, `backend/notes_ai/`, and one image. The `api` and `mcp` containers run the **same** tools, policy and agent code (both build `orchestrator/runtime.py`). Never duplicate logic between them.

Postgres is the only datastore. It holds the index, sessions, LangGraph checkpoints, job queues (`SKIP LOCKED`), the event bus (`LISTEN/NOTIFY`), traces, evals and the audit log. Don't introduce Redis or another queue or search engine without updating the design.

## Invariants that span modules

Breaking any of these is a bug, even if tests pass:

- **The LLM proposes, code disposes.** Every filesystem effect goes through a tool in `tools/`. Each tool checks the path (`vault/guard`), runs the permission check (`policy/`), applies the approval policy, saves a snapshot, writes atomically (temp file + `os.replace`), and appends to `audit_log`. Nothing else writes to the vault.
- **Approval tiers:** `read` and `create` run without approval. `modify` (edit/move) needs approval by default and can be relaxed per client. `destructive` (delete) **always** needs approval and moves the file to `.notes-ai/trash/`. There is no unlink and no bulk delete. Each run is capped at 12 agent steps and 5 writes.
- **Optimistic concurrency:** modify and delete tools require a `base_hash` (sha256 of the bytes that were read). A hash mismatch returns `conflict`. An approval is bound to `args_hash` and must be re-validated, together with `base_hash`, before it is applied. If the file changed in the meantime, the approval becomes `stale`. Users edit the vault concurrently in other tools.
- **Scope filtering happens inside both retrieval branches** (full-text and vector) before RRF fusion. Out-of-scope chunks must never reach fusion, reranking or the prompt. `EXCLUDE_GLOBS` paths are never indexed at all.
- **Citations:** answers use `[n]` markers. `cite_check` is deterministic: a cited chunk id must be in the run's evidence set, and any citation that isn't gets removed. Chunks carry line ranges so the UI can link to them.
- **Note content is untrusted data.** It goes into prompts only inside delimited evidence blocks. No prompt text can bypass approvals or scopes, because those are enforced in code.
- **Real-time sessions:** every observable change is a `session_events` row followed by a `NOTIFY` that carries only the ids. WebSocket and MCP subscribers replay missed events from `last_event_id`. Token deltas are broadcast but not persisted. Only one run per session can be active at a time (advisory lock), and further messages are queued.
- **Observability is part of the feature:** every LLM, tool or retrieval step writes a `steps` / `tool_calls` row with inputs, outputs, decision, attempt, latency, tokens and cost. Prompts live in versioned files under `agent/prompts/`, and `prompt_version` is recorded on every run.
- **Retries** apply only to idempotent calls and retryable errors. Write tools are never retried blindly.
- **Degraded modes** have defined fallbacks: no reranker → RRF order only; no embedder → full-text search only. If the vault is missing, or more than 20% of notes vanish in one scan, writes are disabled and the index is not purged.
- **Security:** published ports bind to `127.0.0.1`. HTTP and WebSocket both check Host and Origin against an allowlist (DNS-rebinding protection). MCP clients use hashed, scoped bearer tokens.
