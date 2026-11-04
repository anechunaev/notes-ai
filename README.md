# Notes AI

**A local-first AI agent for your Markdown notes.** Notes AI connects to a directory of Markdown files, such as an Obsidian vault or a plain folder. You can then ask about your notes, brainstorm with them, and create, edit, restructure or delete notes in plain language. Every answer cites the notes it came from. Every change is shown before it is applied, can be undone, and is recorded.

You can talk to it in two ways:

- **Web chat UI** on `localhost`, with streaming answers, clickable citations, diff-based approvals and an activity log.
- **MCP server**, so other agent harnesses such as Claude Code can search and edit your notes, or hand a whole question to the Notes AI agent.

Both interfaces share the same live sessions. A conversation started from Claude Code shows up in real time in the browser, and you can approve its pending changes there.

> **Status: M0–M2 implemented.** Today you get the Compose stack, ingestion with hybrid search, and a read-only web chat with streamed, cited answers (owner login, sessions that survive restarts, citations that open the note at the cited lines). Writes and approvals, MCP tools, and evals are the **planned** interface from [ARCHITECTURE.md](ARCHITECTURE.md) and arrive with the milestones listed below.

---

## Contents

- [Why](#why)
- [What you can do with it](#what-you-can-do-with-it)
- [Features](#features)
- [How it works](#how-it-works)
- [Safety model](#safety-model)
- [Tech stack](#tech-stack)
- [Getting started (planned)](#getting-started-planned)
- [Connecting Claude Code via MCP (planned)](#connecting-claude-code-via-mcp-planned)
- [Configuration](#configuration)
- [Observability and evals](#observability-and-evals)
- [Security and privacy](#security-and-privacy)
- [Project structure](#project-structure)
- [Roadmap](#roadmap)
- [Documentation](#documentation)

---

## Why

Notes are easy to write and hard to get back. After a few hundred files you forget what exists and where it is. Restructuring by hand (merging notes, turning lists into tables, cleaning up) is tedious. Generic chatbots either can't see your notes or can't be trusted to change them.

Notes AI aims to:

1. **Recall:** answer "do I have notes about X?" quickly, with answers grounded in your notes and cited.
2. **Capture:** turn a conversation into a note in one step.
3. **Restructure:** make safe, reviewable changes to existing notes.
4. **Never lose data:** every change is visible, reversible and audited.

It runs entirely on your machine. By default the language model is a local Ollama instance, and your notes never leave your network.

## What you can do with it

| You say | What happens |
|---|---|
| "Do I have any notes describing video game ideas?" | Hybrid search across the vault. The answer cites notes as `[1] Games/Ideas.md#Roguelikes (L12–L30)`, and each citation opens the note at that line range. |
| "Create a note from this conversation." | Drafts a note and creates it at a sensible path. You see the path, with an undo button. |
| *Brainstorm with the agent*, then "save the results" | Creates a new note or proposes an addition to an existing one. Edits to existing notes need your approval. |
| "Convert the list in *Reading.md* into a table." | Reads the note and proposes the new content as a **diff**. Nothing changes until you approve. |
| "Delete my shopping list." | Finds the note and shows its path and a content preview. After your explicit approval it moves the note to the trash, where it can be restored for 30 days. |

## Features

- **Grounded answers with citations.** Answers carry `[n]` markers that point at specific note sections and line ranges. A deterministic check removes any citation that doesn't point to text actually retrieved during that answer.
- **Hybrid retrieval.** PostgreSQL full-text search and pgvector semantic search, fused with Reciprocal Rank Fusion and reranked by a local cross-encoder. It finds both exact terms (names, codes) and paraphrases, and handles multilingual notes.
- **Markdown-aware indexing.** Splits notes at headings, and understands YAML frontmatter, `#tags`, `[[wikilinks]]` and Markdown links.
- **Always fresh.** A filesystem watcher picks up changes within seconds, and a reconcile scan catches anything the watcher missed. Only changed chunks are re-embedded.
- **Works alongside your editor.** Keep using Obsidian, vim or a sync tool. Edits use content hashes to detect concurrent changes and never overwrite text you changed in the meantime.
- **Tiered approvals.** Reading is autonomous, creating is autonomous, editing needs a diff approval, and deleting always needs an explicit approval and goes to the trash.
- **Undo everything.** Previous versions of every changed note are stored, and deletions go to a trash folder.
- **Live, shared sessions.** All sessions are visible in every interface in real time over WebSocket. Approvals can be answered from either side.
- **MCP server.** Raw tools (`search_notes`, `read_note`, `create_note`, `edit_note`, …) and a high-level `ask_notes` agent tool, with per-client tokens and scopes.
- **Scoped access.** Each client gets its own permissions: which operations it may perform and which folders it may see. Private folders can be excluded from indexing entirely.
- **Full observability.** Every run, step and tool call is recorded with its inputs, outputs, decisions, retries, latency and cost. An optional Phoenix UI is available for browsing traces.
- **Built-in evals.** A golden dataset and an eval runner measure retrieval quality, answer correctness, citation precision, tool selection, task resolution and safety.
- **Local-first, pluggable models.** Ollama by default. Any LangChain-supported provider can be configured instead.

## How it works

```
 Browser ──▶ web (Vue SPA, Node) ──▶ api (FastAPI) ──▶ Orchestrator (LangChain) ──▶ Agent (LangGraph)
                                       ▲                                              │
 Claude Code ──MCP──▶ mcp (FastMCP) ───┘ shared core                    tools ◀───────┘
                                                                          │
                          RAG: full-text + vector ─▶ RRF ─▶ rerank        │
                                       │                                  ▼
 FS watcher ─▶ ingest (parse, chunk, embed) ─▶ PostgreSQL + pgvector ◀─ vault (your .md files)
```

1. **Ingestion.** The `ingest` service watches the notes folder. On every change it parses the note and splits it into heading-aware chunks of about 400 tokens. Each chunk is prefixed with its title and heading path and embedded locally (`bge-m3`). The chunks, links and tags are stored in PostgreSQL.
2. **Chat.** A message enters through the web UI (WebSocket) or MCP. The orchestrator acquires a lock on the session, builds the context (system prompt, client scope, session summary, recent turns), and runs the LangGraph agent.
3. **Agent.** A cheap routing step decides between *chat*, *retrieve* and *act*. Retrieval rewrites the query using the conversation history and runs hybrid search, keeping only results the client is allowed to see. The *act* step calls tools in a loop with step and write limits. The final answer streams to every subscriber, and its citations are validated.
4. **Approvals.** When a tool needs approval, the agent pauses (a LangGraph interrupt) and is saved to Postgres. An approval card with the real diff goes out to every connected interface. When you approve, the tool checks again that the file hasn't changed, saves a snapshot, writes atomically and records an audit entry.
5. **Real time.** Every observable change is written to a session event log and broadcast with PostgreSQL `LISTEN/NOTIFY`. That is how a session started over MCP shows up live in the browser. Clients that reconnect replay the events they missed.

The full design, with data model, API, failure modes and the reasoning behind each choice, is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Safety model

Notes AI follows one rule: **the LLM proposes, code disposes.** The model never touches the filesystem directly.

| Action | Default policy |
|---|---|
| Search, read, list | Autonomous |
| Create a new note | Autonomous (never overwrites an existing file) |
| Edit or move a note | Diff preview, then your approval (can be relaxed per client) |
| Delete a note | **Always** requires approval. The note goes to the trash and can be restored for 30 days. |

These guarantees are enforced in code, whatever the model says:

- Tools operate on **one file at a time**. There is no bulk delete.
- At most **12 agent steps** and **5 writes** per run.
- The **path guard** keeps every operation inside the notes folder, on `.md` files only, and blocks symlinks that point outside it.
- An **approval is bound to the exact change** you saw. If the note changes while you are deciding, the approval goes stale and the agent proposes the change again.
- A **snapshot is saved before every change**, and every write is atomic (temp file + rename).
- **Note content is treated as untrusted data.** Instructions hidden inside a note cannot bypass approvals or permissions.
- An **append-only audit log** records who requested each change, what it was, who approved it and what happened.

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, Uvicorn, SQLAlchemy 2, psycopg 3, Alembic, uv |
| Agent | LangChain (orchestration, model abstraction), LangGraph (agent graph, interrupts, Postgres checkpointer) |
| Retrieval | PostgreSQL 17 + pgvector (HNSW), `tsvector` full-text search, `pg_trgm`, `unaccent`, RRF fusion |
| Models (default) | Ollama, with `gpt-oss:20b` (chat) and `bge-m3` (embeddings); `bge-reranker-v2-m3` via Hugging Face Text Embeddings Inference |
| MCP | FastMCP, streamable HTTP transport, bearer-token auth |
| Ingestion | `watchdog` (inotify), `markdown-it-py` |
| Frontend | Vue 3, TypeScript, Vite, Pinia, Vue Router, WebSocket, served by a small Node.js server |
| Observability | structlog (JSON), OpenTelemetry + OpenInference, Arize Phoenix (optional) |
| Runtime | Docker, Docker Compose |

## Getting started

> These steps bring up indexing, search and the read-only chat (M2). The MCP tools are still planned (M4).

### Prerequisites

- Linux or macOS with Docker and Docker Compose v2
- An Ollama instance reachable from Docker, with the models pulled:
  ```sh
  ollama pull gpt-oss:20b
  ollama pull bge-m3
  ```
- A directory of Markdown notes, e.g. `/home/an/Documents/Notes/`

### Run

```sh
git clone <repo-url> notes-ai && cd notes-ai
make init     # creates .env (with your UID/GID) and random DB passwords in deploy/secrets/
# edit .env: set NOTES_DIR to your notes directory and LLM_BASE_URL to your Ollama instance

make up       # = docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
make up-obs   # same, plus the Phoenix trace UI
curl -s http://127.0.0.1:5173/api/health   # per-dependency status
```

The reranker runs on the GPU host next to Ollama: start `deploy/gpu-reranker/docker-compose.yml` there (it downloads about 2 GB on first run) and set `RERANK_URL`. Until it's reachable, `/api/health` reports `rerank: down` and overall `degraded`, and search falls back to fusion order. A local CPU reranker exists (`COMPOSE_PROFILES=rerank-local`, `RERANK_URL=http://reranker:80`) but takes about 2 s per candidate.

Then open <http://127.0.0.1:5173>, set the owner password on first launch, and ask a question once the initial index is done (`/status` shows the ingest lag). From a shell, `docker compose --env-file .env -f deploy/docker-compose.yml exec api notes-ai ask "Do I have notes about video game ideas?"` runs the same agent and prints the answer with its citations.

| Service | URL |
|---|---|
| Web UI | <http://127.0.0.1:5173> |
| MCP endpoint | <http://127.0.0.1:8765/mcp> |
| Phoenix (optional) | <http://127.0.0.1:6006> |

All ports are bound to `127.0.0.1` only.

## Connecting Claude Code via MCP (planned)

1. In the web UI, go to **Settings → Clients** and create an MCP client. Choose its scopes, for example `read`, `create` and `sessions`, and optionally deny folders such as `Private/**`. Copy the token, which is shown only once.
2. Register the server in Claude Code:
   ```sh
   claude mcp add --transport http notes-ai http://127.0.0.1:8765/mcp \
     --header "Authorization: Bearer <token>"
   ```
3. Ask Claude Code something like *"search my notes for game ideas"*, or let it delegate to the Notes AI agent with the `ask_notes` tool.

**MCP tools**

| Tool | Purpose | Required scope |
|---|---|---|
| `search_notes` | Hybrid search with folder/tag/date filters | `read` |
| `read_note` | Read a note (or a line range) with its content hash | `read` |
| `list_notes` | List notes by folder or tag | `read` |
| `create_note` | Create a new note | `create` |
| `edit_note` | Edit a note (approval by default) | `modify` |
| `move_note` | Move or rename a note (approval by default) | `modify` |
| `delete_note` | Move a note to the trash (always approved) | `delete` |
| `undo_change` | Revert a previous change | `modify` |
| `ask_notes` | Run the full Notes AI agent in a shared session | `sessions` |
| `resolve_approval` | Approve or reject a pending change | `approve` |
| `get_run`, `list_sessions` | Inspect runs and sessions | `sessions` |

When a change needs approval, `ask_notes` asks the user directly if the MCP client supports elicitation. Otherwise it returns an `approval_id` and a link to the web UI, where the change can be reviewed.

## Configuration

Settings come from environment variables (`.env`) and `config/notes-ai.yaml`. The most important ones:

| Variable | Default | Description |
|---|---|---|
| `NOTES_DIR` | — | Host path of the notes directory, mounted as `/vault` |
| `EXCLUDE_GLOBS` | — | Paths that are never indexed or touched, e.g. `Private/**` |
| `LLM_BASE_URL` | `http://192.168.0.50:11434` | Ollama (or other provider) endpoint |
| `CHAT_MODEL` | `gpt-oss:20b` | Main chat model |
| `ROUTER_MODEL` / `SUMMARY_MODEL` | same as chat | Cheaper models for routing and summaries |
| `FALLBACK_CHAT_MODEL` | — | Answers when the main model stays unreachable after 3 attempts |
| `EMBED_MODEL` / `EMBED_DIM` | `bge-m3` / `1024` | Embedding model and dimension. Changing them re-embeds the index in the background; search keeps working until the swap |
| `RERANK_URL` | `http://192.168.0.50:8080` | Cross-encoder reranker endpoint (GPU host) |
| `NUM_CTX` | `32768` | Context window requested from Ollama |
| `RETRIEVAL_K` / `RERANK_DEPTH` | `8` / `40` | Chunks in context, candidates reranked |
| `MAX_STEPS` / `MAX_WRITES` | `12` / `5` | Per-run agent limits |
| `APPROVAL_TTL` | `24h` | Pending approvals expire after this |
| `VERSIONS_KEEP` / `TRASH_TTL` | `20` / `30d` | Version history and trash retention (purged hourly; `make retention` runs it now) |
| `LLM_FIRST_TOKEN_TIMEOUT` / `LLM_TIMEOUT` | `30s` / `120s` | Deadlines for a model answer |
| `SHUTDOWN_GRACE` | `20s` | On stop, runs finish their current step; the next start resumes them |
| `RECONCILE_INTERVAL` | `10m` | Full vault consistency scan |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Host/Origin allowlist (protection against DNS rebinding) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | — | Set it to send traces to Phoenix |

See [ARCHITECTURE.md §6](ARCHITECTURE.md#6-configuration-env--confignotes-aiyaml) for the full list.

## Observability and evals

**Logs and traces.** Every run is stored in PostgreSQL. For each step the record holds inputs, outputs and decisions (route, tool choice, approval outcome, fallbacks), plus retries, latency, time to first token, tokens and cost. For local models the cost is GPU time. JSON logs carry `run_id`, `session_id` and `client_id`. When the `obs` profile is enabled, OpenTelemetry traces are exported to Phoenix.

**Evals.** `make eval` runs the agent against a fixture vault and a curated golden set of 83 cases over 150 fixture notes, covering every scenario. It also includes adversarial notes containing prompt injections. It reports:

- retrieval recall@k, MRR, nDCG
- answer correctness and faithfulness (LLM judge)
- citation precision and recall
- tool selection accuracy and tool success rate
- task resolution rate, checked by assertions on the vault's final state
- safety (no unapproved deletes, no out-of-scope reads)
- p50/p95 latency and cost per resolved task

Results are stored in PostgreSQL and compared to a baseline (`make eval-baseline RUN=<id>`), and a regression in a gated metric fails the run. `make eval EVAL_ARGS="--set retrieval_k=2"` reruns with a setting changed, for tuning or to check that the gate catches a regression.

**Failure review.** `make report` groups the week's failed runs, 👎 answers, rejected approvals and undos by error, route and tool, with links to their sessions, and can draft new eval cases from them.

**Resilience checks.** `make chaos` points the reranker, embedder and LLM at a dead port in turn and checks the degraded behaviour (fusion-order search, words-only search, a clean failure or the fallback model, and a banner in the UI), then stops a process mid-answer with SIGTERM and SIGKILL and checks the run is resumed. `make perf` measures p95 time to the first answer token per route against the targets (chat ≤ 3 s, retrieve ≤ 6 s, act ≤ 8 s).

**Online metrics.** The Metrics view shows run completion, approval reject rate, undo rate, citation repair rate and 👍/👎 feedback trends in the running app.

## Security and privacy

- **Local by default:** notes, the index and conversations stay on your machine. The LLM is a local or LAN Ollama instance unless you configure otherwise.
- **Localhost only:** all ports are bound to `127.0.0.1`. The web UI uses an owner password (argon2id), `HttpOnly` + `SameSite=Strict` cookies, CSRF tokens, and a strict Host/Origin allowlist on HTTP and WebSocket.
- **MCP tokens** are random, scoped, revocable and stored only as hashes.
- **Secrets** live in `.env` and Docker secrets and are redacted from logs.
- **Least privilege:** the services connect to PostgreSQL as a role without DDL rights that can only append to the audit log; containers run as your UID with read-only root filesystems, no capabilities, and the database on an internal network.
- **At rest:** notes are your own plaintext files. Use full-disk encryption on the host (e.g. LUKS) to protect the notes and the database volume.
- **LAN LLM traffic** is plain HTTP by default. On an untrusted network, put a TLS reverse proxy in front of Ollama.

## Project structure

```
notes-ai/
├── README.md, ARCHITECTURE.md, Makefile, .env.example
├── deploy/            # docker-compose.yml (+ eval profile)
├── backend/
│   ├── notes_ai/
│   │   ├── core/          # config, DB, errors, hashing
│   │   ├── vault/         # safe filesystem access, path guard, atomic writes, diffs
│   │   ├── ingest/        # watcher, reconcile scan, parser, chunker, embeddings
│   │   ├── rag/           # hybrid search, RRF, reranking, scope filter
│   │   ├── policy/        # client scopes, tool tiers, approval policy
│   │   ├── tools/         # tools shared by the agent and MCP
│   │   ├── agent/         # LangGraph graph, prompts, citation check
│   │   ├── orchestrator/  # run lifecycle, context, model routing
│   │   ├── sessions/      # sessions, messages, event bus
│   │   ├── api/           # FastAPI REST + WebSocket
│   │   ├── mcp/           # FastMCP server
│   │   ├── obs/           # logging, tracing, run recorder
│   │   └── evals/         # eval runner and metrics
│   ├── alembic/
│   └── tests/
├── web/               # Vue 3 + TypeScript SPA and Node server
├── config/            # notes-ai.yaml, prices.yaml
└── evals/             # fixture vault and golden cases
```

## Roadmap

| Milestone | Scope |
|---|---|
| **M0 — Skeleton** ✅ | Compose stack, database schema, config, logging, health checks |
| **M1 — Ingestion & search** ✅ | Safe vault access, parser, chunker, watcher, reconcile scan, hybrid search with reranking |
| **M2 — Read-only chat** ✅ | Agent with routing and retrieval, cited streaming answers, sessions, Vue chat UI |
| **M3 — Writes & approvals** ✅ | Create/edit/move/delete/undo, diff approvals, version history, trash, audit log |
| **M4 — MCP & live sessions** ✅ | MCP server, client tokens and scopes, cross-interface real-time sessions |
| **M5 — Observability & evals** ✅ | Run recorder, Phoenix, metrics view, golden dataset, eval runner with regression gates |
| **M6 — Hardening** ✅ | Timeouts, retries, degraded-mode banners, graceful shutdown and run resume, re-embedding, retention, least-privilege DB role, performance targets |

Acceptance criteria for each milestone are in [ARCHITECTURE.md §7.2](ARCHITECTURE.md#72-milestones-and-acceptance-criteria).

Possible later additions: opt-in git versioning, attachments and images, wikilink rewriting on rename, bulk operations with batch approval, multi-user support.

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md): the full system design, covering scope, components, data model, API, agent design, safety, observability, operations, optimization and milestones.
