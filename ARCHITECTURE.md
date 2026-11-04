# Notes AI — Architecture

Status: draft v1 (2026-10-30). Project overview: [README.md](README.md).
This document is the reference for creating implementation tasks. Section 7 lists milestones with acceptance criteria.

---

## 0. Summary

Notes AI is a single-user, local-first agent over a directory of Markdown notes. The user talks to it through a **web chat UI** (Vue SPA on localhost) or through an **MCP server** (for harnesses like Claude Code). The agent answers questions with **verifiable citations** and can create, edit, move and delete notes under a **tiered approval policy**. Sessions are shared in real time: a conversation started over MCP shows up live in the web UI, and the web UI can answer its pending approvals.

Key decisions:

| Topic | Decision |
|---|---|
| Users | One owner. Access is controlled per **client** (web UI, each MCP token) through scopes: allowed operations and allowed folder globs. |
| Agency | Read/search: autonomous. Create: autonomous. Edit/move: diff, then approval. Delete: always approved, moved to trash. |
| MCP | Exposes raw tools plus a high-level `ask_notes` agent tool. MCP sessions are visible and approvable in the web UI. |
| External editors | Expected (Obsidian, vim, sync tools). Optimistic concurrency via content hashes. No git. Versions are kept in Postgres. |
| Models | Local-first via Ollama (`gpt-oss:20b` chat, `bge-m3` embeddings), local cross-encoder reranker. Providers can be swapped by config. |
| Storage | PostgreSQL 17 + pgvector for everything: index, sessions, checkpoints, queues, traces, evals, audit. |
| Observability | Own Postgres tables are the source of truth. Optional Arize Phoenix container via OpenTelemetry for trace browsing. |
| UI | Vue 3 + TypeScript + Vite + Pinia, served by a Node.js container, WebSocket for live events. |

---

## 1. Scope and Assumptions

### 1.1 User and problem
- **User:** one knowledge worker with a growing local Markdown vault (e.g. `/home/an/Documents/Notes/`), possibly edited in Obsidian or a text editor at the same time.
- **Problem:** notes are easy to write and hard to get back. The user forgets what exists and where, and restructuring by hand (merging, converting lists to tables, cleanup) is tedious. Generic chatbots either can't see the notes or can't be trusted to change them safely.

### 1.2 Outcomes to improve
1. **Recall:** time to find "do I have notes about X?" goes down, and answers are **grounded and cited**.
2. **Capture:** conversation → note in one step (brainstorm, then save).
3. **Restructuring:** safe, reviewable transformations of existing notes.
4. **Trust:** zero data loss. Every change is visible, reversible and audited.

### 1.3 What AI handles vs deterministic code

| AI (LLM) | Deterministic code |
|---|---|
| Understanding intent, routing (answer / search / act) | Parsing, chunking, embedding, indexing |
| Rewriting queries with conversation history | Hybrid search, fusion, permission filtering |
| Synthesizing answers with citations | Citation validation (cited ids must have been retrieved) |
| Drafting new notes, transforming content (list → table) | File IO, path validation, atomic writes, diffs |
| Choosing tools and arguments | Approval gating, versioning, trash, audit |
| Summarizing long sessions | Rate limiting, auth, scopes, retries, timeouts |

Rule: **the LLM proposes and code disposes.** The model never touches the filesystem directly. Every effect goes through a tool that validates, gates and records it.

### 1.4 Agency level

| Tier | Tools | Default policy | Configurable |
|---|---|---|---|
| `read` | `search_notes`, `read_note`, `list_notes` | autonomous | — |
| `create` | `create_note` | autonomous (fails if the path exists) | can require approval |
| `modify` | `edit_note`, `move_note` | approval with diff preview | can be set to autonomous per client |
| `destructive` | `delete_note` | **always** approval, soft delete to trash | cannot be relaxed |

Hard limits that apply regardless of policy:
- One target file per destructive approval. There is no bulk delete tool.
- At most 12 agent steps (LLM ↔ tool turns) per run, and at most 5 write operations per run.
- Notes larger than 1 MB are read-only for the agent.

### 1.5 Scope buckets

**DATA**
- Source: `*.md` files in the vault, with YAML frontmatter, `#tags`, `[[wikilinks]]`, Markdown links, headings, lists and tables.
- Ignored: `.obsidian/`, `.git/`, `.trash/`, `.notes-ai/`, hidden files, non-`.md` files (attachments are out of scope for v1), and user-configured `exclude_globs` (e.g. `Private/**`). Excluded notes are **never indexed**.
- Derived (Postgres): notes metadata, chunks + embeddings, links, tags, note versions, trash records, sessions, messages, events, checkpoints, runs/steps/tool calls, approvals, audit log, evals, feedback.

**TYPES OF INPUT**
- Chat messages from the web UI (WebSocket).
- MCP tool calls (streamable HTTP) from external harnesses.
- Filesystem events (inotify) and periodic reconcile scans.
- Approval decisions (web UI, MCP `resolve_approval`, or MCP elicitation).
- User feedback (👍/👎 + comment, undo actions).
- Admin/config changes (client tokens, scopes, policy).

**OPERATING CONSTRAINTS**
- Single host, Docker Compose, all published ports bound to `127.0.0.1`.
- The LLM runs over the network: dev Ollama at `http://192.168.0.50:11434` with `gpt-oss:20b`, plain HTTP on the LAN.
- A 20B model has limited reasoning and a finite context window. Configure Ollama `num_ctx` to 16k–32k and keep prompts compact. Tool calling is supported but can be error-prone, so validate it strictly.
- Target vault size is up to about 10k notes / 100k chunks. Above that, HNSW parameters need retuning.
- The vault is a bind mount, so writes by the app and writes by other editors race on the same files.

**RISKS**

| Risk | Mitigation (section) |
|---|---|
| Data loss from a bad edit or delete | approvals, version snapshots, trash, atomic writes (2.6, 2.7) |
| Prompt injection via note content or MCP input | content treated as untrusted data, approvals bound to args hash, scopes (2.8) |
| Hallucinated or wrong citations | `cite_check` validation, citation evals (2.4, 3.2) |
| Stale index | watcher + reconcile scan + index lag metric (4.2) |
| Conflict with an external editor | `base_hash` optimistic concurrency (2.6) |
| A malicious website calling localhost (DNS rebinding / CSRF) | Origin/Host allowlist, SameSite cookies, CSRF token (4.3) |
| Plaintext LAN traffic to the LLM | documented, optional TLS proxy (4.3) |
| A weak model mis-selecting tools | strict schemas, repair retry, tool-selection evals (2.5, 3.2) |

### 1.6 User scenarios → system behaviour

| Scenario | Route | Tools | Approval |
|---|---|---|---|
| "Do I have notes about video game ideas?" | retrieve | `search_notes` (+ `read_note`) | none. The answer cites notes. |
| "Create a note from this conversation" | act | `create_note` | none (create tier). The created path is shown with an undo button. |
| Brainstorm, then save results | chat → act | `create_note` or `edit_note` | edit needs approval |
| "Convert the list in note X into a table" | act | `read_note` → `edit_note(base_hash)` | diff approval |
| "Delete my shopping list" | act | `search_notes` → `delete_note` | always. The card shows the path + content preview. |

---

## 2. Architecture

### 2.1 Containers (docker-compose)

```
                         host: 127.0.0.1 only
 ┌───────────┐  :5173   ┌────────────┐  /api,/ws  ┌──────────────────────────────┐
 │  Browser  │ ───────▶ │ web (Node) │ ─────────▶ │ api (FastAPI)                │
 └───────────┘          │ Vue SPA    │            │ auth · rate limit · REST/WS  │
                        └────────────┘            │ Orchestrator (LangChain)     │
 ┌───────────┐  :8765/mcp                         │ Agent (LangGraph)            │
 │ MCP client│ ─────────────────────▶ ┌────────┐  │ Session hub                  │
 │ (Claude   │                        │  mcp   │  └──────┬───────────────────────┘
 │  Code)    │                        │FastMCP │         │ shared notes_ai core pkg
 └───────────┘                        └───┬────┘         │
                                          ▼              ▼
             ┌──────────┐  NOTIFY   ┌─────────────────────────────┐   ┌──────────┐
             │  ingest  │ ───────▶  │ db: Postgres 17 + pgvector  │   │ reranker │
             │ watcher  │ ◀───────  │ pg_trgm, unaccent           │   │ (HF TEI) │
             │ + worker │  jobs     └─────────────────────────────┘   └──────────┘
             └────┬─────┘                                                 ▲
                  │ ro                 ┌────────────────────────┐         │ api/mcp
     ┌────────────▼──────────┐  rw     │ Ollama (LAN, external) │◀── api, mcp, ingest
     │ vault bind mount      │◀─ api, mcp   gpt-oss:20b, bge-m3 │
     │ /home/an/Documents/   │         └────────────────────────┘
     │ Notes → /vault        │         ┌────────────────────────┐
     └───────────────────────┘         │ phoenix (optional)     │◀── OTLP from api/mcp/ingest
                                       └────────────────────────┘
```

| Service | Image / tech | Responsibility | Mounts / ports |
|---|---|---|---|
| `web` | Node 22, Vue 3 + TS + Vite + Pinia (build), small Node server (e.g. Fastify + `@fastify/http-proxy`) | Serves the SPA, proxies `/api/*` and `/ws` to `api`, adds security headers (CSP) | `127.0.0.1:5173` |
| `api` | Python 3.12, FastAPI, Uvicorn | Auth, rate limiting, REST + WebSocket, orchestrator, LangGraph agent runs, session hub | vault `rw`, internal `:8000` |
| `mcp` | Python 3.12, FastMCP (streamable HTTP) | MCP tools. Uses the same core package and DB. Agent runs for `ask_notes` happen in-process. | vault `rw`, `127.0.0.1:8765` |
| `ingest` | Python 3.12, `watchdog`, worker | FS watching, reconcile scans, parsing, chunking, embedding, upserting | vault `ro` |
| `db` | `pgvector/pgvector:pg17` | All persistent state | named volume, internal only |
| `reranker` | `ghcr.io/huggingface/text-embeddings-inference` with `BAAI/bge-reranker-v2-m3` | Cross-encoder rerank endpoint. Runs on the GPU host next to Ollama (`deploy/gpu-reranker/`, `RERANK_URL`): on CPU it measured ~1.9 s per pair, far over the 5 s budget for 40 candidates. A local CPU container is available as the opt-in `rerank-local` profile. | GPU host `:8080` (LAN) |
| `phoenix` | `arizephoenix/phoenix` (compose profile `obs`) | Trace UI fed by OTLP | `127.0.0.1:6006` |

Ollama and the reranker are **not** containers in the cluster by default. Their URLs are configured (`LLM_BASE_URL`, `EMBED_BASE_URL`, `RERANK_URL`).

All Python services share one package, `notes_ai`, and one image with different entrypoints (`notes-ai api|mcp|ingest|eval|admin`).

Startup order: `db` (healthy) → `migrate`, a one-shot `notes-ai migrate` (`alembic upgrade head`) → `api`, `mcp`, `ingest` → `web` (once `api` is healthy). Nothing depends on `reranker`, so its absence is a degraded mode, not a startup failure. Container healthchecks use `notes-ai healthcheck api|mcp|ingest`: a liveness URL for the servers, and a heartbeat file for `ingest`. The DB password is a Compose secret (`deploy/secrets/db_password.txt`, read from `/run/secrets/db_password`). Python containers run read-only with a `/tmp` tmpfs, `cap_drop: [ALL]`, and the host UID/GID.

### 2.2 Internal module layout (`backend/notes_ai/`)

| Module | Responsibility |
|---|---|
| `core/` | config (pydantic-settings), DB engine/session, IDs, errors, time, hashing, retries and stream deadlines (`retry.py`) |
| `vault/` | `VaultFS`: path guard, atomic read/write/move/trash, hashing, diff generation |
| `ingest/` | watcher, debouncer, reconcile scanner, Markdown parser, chunker, embed client, upsert, re-embedding (`reembed.py`) |
| `rag/` | query embedding, FTS branch, vector branch, RRF fusion, reranker client, scope filter |
| `policy/` | client scopes, tool tiers, approval policy, permission checks |
| `tools/` | tool implementations (shared by agent and MCP), schemas, result envelopes |
| `agent/` | LangGraph graph, nodes, prompts, `cite_check`, checkpointer |
| `orchestrator/` | run lifecycle, session locks, shutdown and resume, context budget and session summaries (`context.py`), model routing, approval resume, retention jobs (`retention.py`) |
| `sessions/` | session/messages/events persistence, event bus (LISTEN/NOTIFY) |
| `api/` | FastAPI app, auth, CSRF, rate limiter, REST routers, WS hub |
| `mcp/` | FastMCP server, token verifier, tool adapters, elicitation |
| `obs/` | structlog setup, OTel setup, run/step recorder, cost table, degraded-mode tracker (`degraded.py`) |
| `evals/` | dataset loader, runner, metrics, judges, report, TTFT check (`perf.py`) |

### 2.3 Control flows

**Chat (web):**
```
UI ──WS user.message──▶ api: auth + rate limit
  └▶ Orchestrator.start_run(session, message, client)
       ├ acquire session advisory lock (else queue the message)
       ├ build context: system prompt + scope + summary + recent messages
       └▶ Agent graph (LangGraph, PostgresSaver thread_id = session_id)
            route ─┬─ chat ─────────────────────────────┐
                   ├─ retrieve: rewrite query → rag.search → ┤
                   └─ act: LLM tool calls ⇄ tools ──────────┤
                                                        respond (stream tokens)
                                                            └ cite_check
       ├ every step → steps/tool_calls rows + session_events
       └ session_events → NOTIFY → every WS/MCP subscriber of the session
```

**Approval (interrupt / resume):**
```
tool(edit_note) → policy says approval needed
  → create approvals row (args_hash, diff, expires_at) → interrupt(approval_id)
  → run status = waiting_approval; event approval.requested to all subscribers
user approves (web | MCP resolve_approval | MCP elicitation)
  → approvals.status = approved, decided_by = client_id
  → Orchestrator.resume(Command(resume={approval_id, decision}))
  → tool re-validates args_hash + base_hash → applies → audit_log
```

**Ingestion:**
```
inotify event ─▶ debouncer (1s per path) ─▶ INSERT ingest_jobs (path, reason)
reconcile scan (startup + every 10 min) ─▶ ingest_jobs for changed/missing/new
worker: SELECT … FOR UPDATE SKIP LOCKED
  → read file, sha256 → unchanged? done
  → parse (frontmatter, tags, links, headings) → chunk
  → diff chunks by chunk_hash → embed only new chunks (batch)
  → single transaction: upsert note, replace chunks/links/tags,
    queue a `folder` job for its folder (and the one it left), delayed 30 s
  → NOTIFY note_changed → UI index status + affected sessions
folder job: members unchanged? done → summary_model call → embed summary → upsert `folders`
```

### 2.4 What the system needs to know (retrieval)

**Parsing (`ingest/parser.py`)**
- Uses `markdown-it-py` with the front-matter plugin.
- Extracts: title (frontmatter `title`, else first H1, else filename), frontmatter dict, tags (frontmatter + inline `#tag`), outgoing links (`[[wikilink|alias]]`, `[text](relative.md)`), heading tree with line numbers.

**Chunking (`ingest/chunker.py`)**
- Heading-aware: every heading section is a candidate chunk.
- Sections over **~400 tokens** are subdivided at paragraph or list-item boundaries with **~12% overlap**. Small adjacent sibling sections are merged up to the limit. Code blocks and tables are never split mid-block.
- Each chunk stores `heading_path` (`["Projects", "Games", "Ideas"]`), `line_start`, `line_end`, `char_start`, `char_end`, `text` (raw), and `chunk_hash = sha256(text)`.
- Embedded text = `"{folder} / {note title} > {heading path}\n\n{text}"`, a contextual prefix that improves retrieval for short sections. The folder (the note's immediate parent, `/` spaced out; omitted at the vault root) names the project the note belongs to, so it is searchable in both branches (the prefix also feeds `tsv`).
- Token counting uses a tokenizer aligned with the embedding model, not character counts: bge-m3's `tokenizer.json` (via `tokenizers`) is baked into the backend image (`EMBED_TOKENIZER`). Windows overlap at block boundaries, so one trailing block of up to 2× the overlap budget may be carried. The contextual prefix omits an H1 that equals the title.
- `chunk_hash = sha256(text)`. On re-index, a chunk keeps its id and embedding when its text, prefix and `embedding_model` are unchanged; only the rest are embedded.

**Hybrid search (`rag/search.py`)**
- Inputs: `query`, `scope` (from the client), `filters` (folder, tags, modified_after/before), `k`.
- Branch A, lexical: `chunks.tsv @@ q` where `q` is the query's terms OR-ed together (`plainto_tsquery('simple', f_unaccent(terms))` with `&` → `|`), ranked by `ts_rank_cd + 0.5 · similarity(notes.title, query)`, top 50. AND-ing every word (`websearch_to_tsquery`) makes natural questions match nothing. Function words are removed from the query only, using a small multilingual stopword list (`rag/stopwords.py`). The `simple` config + `unaccent` keeps the index language-neutral for multilingual notes.
- Branch B, semantic: `embedding <=> :qvec` (cosine) over the HNSW index, top 50, `SET LOCAL hnsw.ef_search = 100` and `hnsw.iterative_scan = relaxed_order` (pgvector ≥ 0.8), so scope-filtered queries still fill their 50 rows. The query embedding runs concurrently with branch A and is cached (LRU).
- **The scope filter and metadata filters are applied inside both branches** (same `WHERE` fragment), so that out-of-scope rows can never reach fusion.
- Fusion: RRF, `score = Σ w_b / (k + rank_b)`, `k = 60`, default weights `w_lex = 1.0`, `w_vec = 1.0` (tuned via evals). Fusion runs in Python over the two ranked id lists and keeps single-branch hits. Ties are broken by `chunk_id`. Fused rows are loaded with the same scope `WHERE` fragment.
- Rerank: the top 40 fused candidates go to the cross-encoder (`/rerank` on TEI). The top **8** go to the LLM context (configurable 6–8). Candidates are deduplicated per note: at most 3 chunks per note.
- **Folder expansion (`rag/folders.py`).** In the user's vault, a folder other than the root holds the notes of one project (`Cooking Rougelite/{Vision, Deck Example, 3D}.md`), so a project question must see all of them, including notes that never use the query's words.
  - Candidate folders: the folders of the top-k chunks, plus up to 3 folders whose **summary** matches the query (lexical + vector over `folders`), fused with RRF.
  - Up to `folder_expand_max_folders` = 3 candidates that are not `collection` folders get **expanded**: the opening chunk (lowest `ord`) of each member note not already in the results is appended, up to `folder_expand_per_folder` = 6 per folder and `evidence_max` = 16 chunks in total.
  - Expanded chunks are ordinary evidence (citable) with `via = "folder"`. They go through the same scope/filter `WHERE` fragment.
  - The result also carries a `FolderContext{path, kind, summary, members}` for each folder in the results.
  - Turned off by `folder_expand_enabled = false`.
- **Folder summaries (ingest, `ingest/folders.py`).** A `folder` job is queued whenever a member is indexed, moved or deleted, and runs after `folder_summary_debounce` = 30 s (immediately under `ingest --once`).
  - It calls `summary_model` once with each member's title and opening text (≤ 300 tokens each, 4000 in total, at most 40 members quoted; the rest are listed by title). The input comes from the index and is quoted as untrusted data.
  - The output is JSON `{kind: project|collection, summary}`. The summary is embedded as `"{folder}\n\n{summary}"`.
  - `inputs_hash` (members' paths + content hashes) and `summary_model` (`model@prompt sha8`) make unchanged folders free. The reconcile scan re-queues folders whose summary is missing or stale.
  - If the LLM is down, the job waits like an embedder outage, and retrieval still groups and expands, treating kind as unknown (expandable).
  - Turned off by `folder_summaries_enabled = false`.
- **Folder scope.** A summary is derived from every member, so it (and a summary hit) is used only when **no live member is outside the caller's scope**. Member lists and siblings are filtered per note like any chunk.
- Output: a `RetrievedChunk` list `{chunk_id, note_id, path, title, heading_path, line_start, line_end, text, score, via}` plus `folders`. Every chunk returned is registered in the run's **evidence set**.

### 2.5 What the system can act on (tools)

All tools live in `tools/`. They are used by the LangGraph agent and exposed 1:1 over MCP. Each tool has a pydantic input schema, a tier, an idempotency class, and a standard result envelope `{ok, data | error{code, message, retryable}}`.

| Tool | Tier | Input | Behaviour | Idempotent |
|---|---|---|---|---|
| `search_notes` | read | `query, filters?, k≤20` | hybrid search (2.4) | yes |
| `read_note` | read | `path, line_start?, line_end?` | returns content + `content_hash` + line numbers. Adds the note's chunks to the evidence set. | yes |
| `list_notes` | read | `folder?, tag?, sort?, limit≤100` | metadata listing | yes |
| `create_note` | create | `path, content, frontmatter?` | fails `exists` if the path exists. Creates parent dirs inside the vault. | yes (by path) |
| `edit_note` | modify | `path, base_hash, new_content` **or** `patch` (list of `{find, replace}`) | verifies `base_hash` equals the current hash, else `conflict`. Diff preview → approval → snapshot → atomic write. | yes (by base_hash) |
| `move_note` | modify | `path, new_path` | fails if the target exists. Approval with from/to. | yes |
| `delete_note` | destructive | `path, base_hash` | approval with content preview → snapshot → move to `.notes-ai/trash/<ts>/<path>` | yes |
| `undo_change` | modify | `change_id` | restores the snapshot from `note_versions` / trash (conflict-checked) | yes |
| `ask_notes` | — (MCP only) | `message, session_id?` | runs the full agent in a session. Returns the answer + citations + pending approvals. | no |
| `resolve_approval` | — (requires the `approve` scope) | `approval_id, decision, comment?` | approves or rejects a pending approval (and applies a run-less one) | yes |
| `get_approval` | — (MCP only) | `approval_id` | status, preview, and the change it made once applied | yes |

**Over MCP (M4)** the registry tools are exposed 1:1 with the same schemas, through the same `tools/runner.py` (scope, policy, audit, recording; `rate_tools_per_min`). Read-before-edit is not enforced there (MCP callers bring their own `read_note`), but `base_hash` is required and re-validated as always. A raw gated write has no run: its approval (`run_id` NULL) lives in the client's `tools` session (one per MCP client, `sessions.kind = 'tools'`), so it shows up in the web UI like any other, and **whoever decides it applies it** (`Orchestrator.decide`), as the requesting client with the approval as the grant. The MCP call meanwhile elicits or waits (2.9) and returns `{status: applied, change}`, the rejection/`stale` error, or `waiting_approval` (then `get_approval` tells the outcome).

`move_note` does not rewrite wikilinks in other notes in v1. It reports the notes that link to the old path (from `note_links`) so the user can decide.

**Two phases (`tools/write.py`).** `prepare` validates the arguments against the real file (path guard, scope, `base_hash`) and computes the preview the user approves: a unified diff for edits, from → to plus backlinks for moves, path and a content head for deletes and creates. `apply` runs in one transaction under the per-path lock and re-checks the policy, the grant and the file hash (2.6). A grant is an `approved` approval bound to the same `args_hash`, or the owner acting directly (an Undo click in the UI). The agent can never produce the latter.

**Undo (`undo_change`, `POST /changes/{id}/undo`).** Every applied change is a `note_versions` row, and undo works from it. The file must still hash to the change's `after_hash`, else `conflict`.
- create → move the note to the trash
- edit → write back the snapshot
- move → move it back (`exists` if the old path is taken)
- delete → restore from the trash (to `<name> (restored).md` if the path is taken)

An undo is itself recorded (`reason = undo`) and sets `undone_by` on the original. It can't be undone in turn (no redo). Its tier is modify, except that undoing a create is destructive (always approved when the agent asks).

### 2.6 Writes, concurrency and versioning

- **Path guard (`vault/guard.py`):** normalize → reject absolute paths, `..`, NUL, and control characters → `realpath` must be inside `VAULT_ROOT` → reject symlinks that resolve outside → extension must be `.md` → reject excluded globs and ignored dirs → client scope globs must allow the path.
- **Optimistic concurrency:** every read returns `content_hash` (sha256 of the bytes). Every modify/delete requires `base_hash`. At apply time, the file is re-hashed under a per-path lock (`pg_advisory_xact_lock(hash(path))`, which also serializes the `api` and `mcp` containers). On mismatch the tool returns `conflict` with the new hash. The agent must `read_note` again and re-propose (counted as a retry).
- **Approval re-validation:** an approval binds `args_hash = sha256(canonical_json(tool, args))`. At resume, the args must hash identically and `base_hash` must still match. If the file changed while the user was deciding, the approval becomes `stale` and the agent re-proposes.
- **Atomic write:** write to `.notes-ai/tmp/<uuid>` on the same filesystem → `fsync` → `os.replace` onto the target. File mode and ownership are preserved (the container runs with the host UID/GID via `user:` in compose).
- **Snapshots:** before any modify, delete or move, the previous content is stored in `note_versions` (`change_id`, path, content, hash, reason, run_id). A create stores the created bytes. The row is also the change log: `after_hash`, `new_path`, `trash_item_id`, `approval_id` and `undone_by` let undo verify and reverse it. The last **20** versions per note are kept, and younger ones (`versions_min_age` = 30 days) too; the newest version of a path and the versions of live trash items are never removed (retention, §3.1).
- **Read-before-edit (agent):** `edit_note` and `delete_note` take a `base_hash` only if `read_note` returned it in the same run, so the model has seen exactly the bytes it changes. MCP callers bring their own `read_note` (`RunContext.read_first = False`).
- **Writes disabled:** when the vault root is unreadable or `service_state['ingest.vault_guard']` holds deletes, write tools return `forbidden: writes are disabled` and no approval is opened.
- **Re-indexing:** a write queues `ingest_jobs` for the paths it touched (`event`, or `delete` held for `move_window`), so the index doesn't depend on inotify seeing the app's own writes.
- **Trash:** deletes move the file into `.notes-ai/trash/<timestamp>/<original path>` and record a row in `trash_items`. Purged after `trash_ttl` = 30 days by the retention job: `VaultFS.purge_trash` unlinks only paths inside `.notes-ai/trash/`, sets `purged_at`, and audits `trash.purge`. Undo restores the file to its original path, or to `<name> (restored).md` if that path is now taken.
- **Self-write echo:** after the app writes a file, the ingest watcher sees the event. The hash will match what the app wrote, and ingestion runs normally. No special casing is needed beyond hash dedupe.

### 2.7 Agent design (LangGraph)

**State:** `messages`, `session_summary`, `evidence: dict[chunk_id, RetrievedChunk]`, `route`, `step_count`, `write_count`, `pending_approval_id?`, `client_scope`, `run_id`.

**Graph:**
```
START → route ──▶ chat ─────────────────────────────▶ respond → cite_check → END
              ├─▶ retrieve (rewrite → search_notes) ─▶ respond
              └─▶ act ⇄ tools ──(gated write)──▶ approval (interrupt) → resolve ─▶ act
                    └─(a turn with no tool call is the answer)────────▶ cite_check
```
- `route`: a cheap structured-output call (`{"route": "chat|retrieve|act"}`) using the last user message + a short history. The router model is constrained to that JSON schema (Ollama `format`). Falls back to `act` (which can call any tool) on a parse failure.
- `retrieve`: a history-aware query rewrite (resolving "it", "that note"; skipped on a session's first turn) → `search_notes` → evidence. Evidence is per run: `[n]` numbers refer to this run's evidence list only, so markers are stripped from earlier answers before they go back into the prompt as history.
- `act`: a ReAct loop with the tools of `tools/registry.py` bound (system prompt `act.md`). It streams each turn. If the turn turns out to call a tool, a `reset` is emitted. A turn without a tool call **is** the answer and goes straight to `cite_check`, with no extra `respond` call. Only the first tool call of a turn runs; the others get a "one call at a time" tool message. At `max_steps` it stops and asks the user to say "continue". An invalid tool-call JSON gets one repair turn, then the run fails `invalid_tool_call`. The same tool + args failing twice with the same error ends the run with an explanation.
- `tools` (a custom node, not LangGraph's `ToolNode`, so that limits, approvals and recording stay in code): `tools/runner.py` validates the args, checks the scope, the write cap (proposals count) and read-before-edit, runs `prepare`, and asks the policy. `auto` applies at once. `approve` inserts the `approvals` row and the `approval.requested` event in one transaction and sets `pending`. Read results add their chunks to `evidence`, so the model cites `[n]` from tool output. Every call writes `steps` + `tool_calls` rows and `tool.started` / `tool.completed` events.
- `approval`: only `interrupt()`. LangGraph re-runs the interrupted node from the top on resume, so it has no side effects.
- `resolve`: re-reads the approval. If approved, it applies it with that grant (args_hash and base_hash re-validated; a conflict marks it `stale`). If rejected or expired, the model gets a tool message with the user's comment.
- `respond`: streams the final answer. The system prompt requires `[n]` citation markers that refer to an evidence list given in the prompt (`[1] path#heading (L10–L24)`). `retrieve` first reorders the evidence so each folder's chunks are adjacent (folders in order of their best chunk; root notes stay single), and the prompt wraps them in `<folder path kind>` blocks with the member titles and the summary (marked not citable). The rule: a folder that isn't a `collection` is one project, answered as one item, citing its notes.
- `cite_check`: deterministic (on the `act` route it repairs markers but never regenerates). It parses the markers and maps each to a `chunk_id`, then verifies each id is in `evidence`. Invalid markers are removed and the answer is flagged `citation_repaired`. If the answer makes factual claims about notes but has zero valid citations, it does **one** regeneration with a stricter instruction, then marks the answer `uncited` in the UI. gpt-oss's native citation style (`【1】`, `【1†L4-L9】`) is normalized to `[n]` first, so a correct citation in that style doesn't cost a regeneration. Flags (`citation_repaired`, `regenerated`, `uncited`, `degraded`) are stored in `messages.meta`. Token deltas stream through LangGraph's custom stream; a regeneration first emits `message.reset`.
- **Checkpointer:** `langgraph-checkpoint-postgres` (`AsyncPostgresSaver` on its own small psycopg pool, with the DB statement timeout), `thread_id = session_id`. The checkpoint's `messages` are the conversation the model sees (the verbatim window, see 2.8); the `messages` table is what the UI shows. Pending interrupts survive restarts.
- **Shutdown and resume (M6):** on SIGTERM the orchestrator stops taking runs (`submit` → 503) and sets the drain flag: every node checks it at its start and raises `RunDrained`, so a run stops at the next node boundary with a clean checkpoint. A run still in a node after `shutdown_grace` (20 s) is cancelled (the checkpoint is then the last finished node; an in-flight write is shielded and completes). Either way the run becomes `interrupted` (event `run.interrupted`, no message). A run whose process died stays `running` with a stale heartbeat. The next drain that holds the session's lock resumes such a run from its checkpoint (`astream(None)`) under the same run id (`run.started {resumed, recovered}`); holding the lock proves the old process is gone, and the sweep kicks those sessions (every `running` run at startup, stale ones after `run_stale_after` = 60 s). A run is resumed **once** (`runs.resumes`); interrupted again, it fails with `interrupted` and an assistant message. A resumed run doesn't apply a write twice: `note_versions.args_hash` + `run_id` identify a write the run already applied, and the replayed call returns that change (step `decision.deduped`) instead of failing with `exists`/`conflict`.
- **Prompts** are versioned files in `agent/prompts/*.md`. `prompt_version` is recorded on every run.

**Model routing (`orchestrator/models.py`)**, built from config. Only the Ollama provider (`ChatOllama`) is wired up so far; other providers plug in there. Answers use `reasoning=True`, so gpt-oss's reasoning stays out of the answer text. The router and the query rewrite use `reasoning="low"`. Models:
- `chat_model` (default `ollama:gpt-oss:20b`, temperature 0.2, `num_ctx` 32768, `keep_alive` 30m)
- `router_model` (defaults to `chat_model`; can be a smaller model)
- `summary_model` (defaults to `router_model`)
- `judge_model` (evals only; can be stronger or remote)
- `fallback_chat_model` (optional)

### 2.8 What the system needs to remember

| Memory | Where | Lifetime |
|---|---|---|
| Conversation state (short-term) | LangGraph checkpoint + `messages` | life of the session |
| Session summary | `sessions.summary` + `summary_upto_message_id` (`orchestrator/context.py`). Before each new run, the turns that fall out of the verbatim window (`history_turns` = 10, shrunk down to `history_min_turns` = 2 while it exceeds `context_budget_ratio` = 60% of `num_ctx`, estimated at 3.5 chars/token) and aren't in the summary yet are folded into it by one `summary_model` call (a `summarize` step, `router_timeout`). The summary goes into the respond/chat/act/rewrite prompts as a delimited `<summary>` block (quoted data). A failed call keeps the old summary. | life of the session |
| Evidence for citations | graph state + `run_evidence` rows (chunk ids + hashes at answer time) | permanent (so old citations can be resolved and flagged as "changed since") |
| User preferences | `user_prefs` (e.g. default folder for new notes, table style, language) | permanent, editable in the UI |
| Long-term knowledge | **the vault itself** | — |

There is no hidden long-term memory store. Anything the user wants remembered becomes a note, visible and editable.

### 2.9 Coordination: sessions and real time

- **Session:** `sessions(id, title, origin_client_id, created_at, status)`. Any client with the `sessions` scope can list and open any session. MCP-origin sessions are tagged in the UI.
- **Removing a session:** *archive* (`PATCH status=archived`) hides it from the list and can be undone (`status=active`). *Delete* (`DELETE /sessions/{id}`, offered from the archive list in the UI) is permanent: it cascades to the session's messages, events, runs/steps/tool calls and approvals, and deletes its LangGraph checkpoint thread. `audit_log` keeps its rows and gets a `session.delete` entry. Delete takes the session's advisory lock and is refused (`409 conflict`) while a run is running, waiting for approval or queued. Because its `session_events` rows are gone, the resulting `session.deleted` event is transient and reaches only subscribers in the same process. Other clients get a 404 on their next request.
- **Event log:** every observable change becomes a row in `session_events(id BIGSERIAL, session_id, type, payload jsonb, created_at)`, followed by `NOTIFY session_events, '<session_id>:<event_id>'`.
- **Fan-out:** each `api` and `mcp` process holds one `LISTEN` connection. The WS hub forwards events to the subscribed sockets. On WS (re)connect the client sends `last_event_id` and the server replays the missing events from the table. NOTIFY payloads carry only ids, so there is no 8 KB payload limit issue.
- **Token streaming:** `message.delta` events are published but **not persisted** individually. Only the final `message.completed` is stored. Late joiners see the completed message, or the partial text from an in-memory buffer if the run is ongoing.
- **Concurrency per session:** one active run per session, enforced by `pg_try_advisory_lock(session_id)`. New user messages while a run is active are queued (`messages.status = queued`) and processed in order. The user can cancel the active run (`run.cancel`).
- **MCP `ask_notes`:** creates or continues a session and blocks until the run completes or hits an interrupt. It sends MCP progress notifications (steps, tools, and a heartbeat every 15 s while waiting). On an approval interrupt:
  1. If the client supports **elicitation** and has the `approve` scope → ask the MCP user to approve or reject the code-computed preview. On 2026-07-28 connections that is a multi-round-trip ask (SEP-2322): the call returns `input_required` with a sealed `request_state` (approval, run, session), and the client's second call carries the answer; it decides the approval and follows the same run without submitting anything again. On older connections it is a server-initiated elicitation request.
  2. Otherwise, or if the user dismisses it → wait up to `mcp_approval_wait` (10 min) for a decision elsewhere (web UI, `resolve_approval`). Once the run resumes (in whichever process decides it), the wait is extended to its `run_timeout` and the same call returns the final answer. If nobody decides in time → return `{status: "waiting_approval", pending_approvals, web_url}`; the client calls `get_run` later or `ask_notes(session_id=…)` again.
- **Feed (M4):** a WS client sends `watch` to receive the session-list events of *every* session (`session.created/updated`, `approval.requested/resolved`, `run.started/waiting/completed/failed/cancelled`), live only: on `watching` (and after `bus.resync`) it reloads its lists. That is how an MCP session appears in an open browser tab. Feed and subscription events share ids, so the client drops duplicates.
- **System events (M6):** `obs/degraded.py` keeps which dependencies live calls found failing in `service_state['degraded.<dep>']` (`llm`, `embed`, `rerank`, `vault`) and announces each change with `NOTIFY system_events '{deps}'` from whichever process saw it (api, mcp or ingest). Every api/mcp process forwards it to all its sockets as a transient `system.degraded {deps}` (also sent on connect while non-empty); the web UI shows one banner line per dependency and also reads `/api/health`'s `degraded`. A recovery seen by any process clears it.
- **Transient events across processes (M4):** token deltas are never persisted, but a run in the `mcp` process must still stream into a browser connected to `api`. Each process coalesces its pending transients per session every ~100 ms into `NOTIFY session_transient '<json>'` (≤ 3000 chars of delta text, well under the 8 KB payload limit), tagged with a per-process origin id so the sender drops its own echo. Receivers update their partial-text buffers (cleared on the run's end event) and deliver to local subscribers.

**WS event types:** `session.created`, `message.created`, `message.delta`, `message.completed`, `run.started` (also on resume, with `resumed: true`), `run.step`, `run.waiting` (parked on an approval), `run.interrupted` (stopped by a shutdown; resumes in the next process), `tool.started`, `tool.completed`, `approval.requested`, `approval.resolved`, `run.completed`, `run.failed`, `run.cancelled`, `session.updated`, `message.feedback` (M5), `note.changed`, `index.status`, `system.degraded`. Transient (never persisted, `id: null`): `message.delta`, `message.reset` (a regenerated answer restarts), `session.deleted` (local to the deleting process), `bus.resync` (the LISTEN connection was re-established: replay from `last_event_id`), `system.degraded`. On `subscribe` the server replays, then sends `subscribed` with the partial text of an active run.

**Approvals and the queue (M3):** a run that hits an approval interrupt is parked as `waiting_approval`, with no task and no lock held. The session's queue is blocked behind it: new messages wait until the approval is decided (`Orchestrator.decide`, shared by REST, WS and MCP) or expires (the sweep). Then the run resumes from its checkpoint (`Command(resume=…)`) under the same run id, with a fresh `run_timeout` window. Cancelling a parked run rejects its approval. A pending approval survives a restart.

**Rate limits (M4, tuned in M6):** `policy/ratelimit.py`: a token bucket per client for chat messages (`rate_chat_per_min`, checked in `Orchestrator.submit`, so REST, WS, MCP and the CLI) and MCP tool calls (`rate_tools_per_min`), per process; and run slots that a session's drain waits for before starting or resuming a run: `max_runs_per_client` per process, and `max_runs_global` **across processes** (one of `max_runs_global` advisory locks `run-slot:<n>`, held for the run), because api and mcp share one GPU. Over the limit → `rate_limited` (retryable, HTTP 429 with `Retry-After`, logged as `policy.rate_limited`).

**Run queue (M2):** a user message is stored `queued` with the sender's `client_id`. The process that takes the session's advisory lock drains the queue in order. The run executes as that client, so a queued message runs with the scope of whoever sent it, and a revoked client's message fails. Each run has a 5 min timeout (`run_timeout`) and can be cancelled (`run.cancelled`). A cancelled or failed run ends with an assistant message that says nothing was changed.

### 2.10 Permissions, blast radius, failure handling, trust boundaries

**Clients and scopes.** A `clients` row = `{id, name, kind: web|mcp|eval, token_hash, scopes[], path_allow[], path_deny[], policy_overrides, revoked_at}`.
- Scopes: `read`, `create`, `modify`, `delete`, `approve`, `sessions`, `admin`.
- The web client (the owner) has all scopes. A typical MCP token: `read, create, sessions`, `path_allow: ["**"]`, `path_deny: ["Private/**"]`.

**Permission check (`policy/check.py`)**, run before every tool call:
`tool.tier ∈ client.scopes` AND path matches `path_allow` and does not match `path_deny` AND not globally excluded → then the approval policy (tier + overrides) decides `auto | approve | deny`.
The same scope globs become the SQL filter in retrieval (2.4), so search results never leak out-of-scope content.

**Blast radius**

| Control | Effect |
|---|---|
| Single-file tools only | no recursive or glob operations exposed |
| Write cap 5/run, step cap 12/run | limits runaway loops |
| Snapshot before every change | any modify is reversible |
| Trash instead of unlink | any delete is reversible for 30 days |
| Path guard | no escape from the vault, no non-Markdown files |
| Approval bound to args_hash + base_hash | approves exactly what the user saw |
| Rate limits | bounds the damage from a compromised token |

**Failure handling in tools:** errors are typed (`not_found`, `exists`, `conflict`, `forbidden`, `invalid_args`, `too_large`, `timeout`, `upstream_unavailable`). `retryable` tells the agent and orchestrator whether a retry makes sense. Tool errors go back to the LLM as tool messages so it can recover (e.g. re-read after a conflict). Repeated identical failures (×2) end the run with an explanation.

**Trust boundaries**
```
[Owner in browser] ──(cookie+CSRF)──▶ api ──▶ policy ──▶ tools ──▶ vault/DB
[MCP client]       ──(bearer token)──▶ mcp ─┘
[Note content]  = UNTRUSTED DATA (may contain injected instructions)
[LLM output]    = UNTRUSTED PROPOSAL (validated by schemas + policy)
[LAN Ollama]    = semi-trusted transport (plain HTTP)
```
- Note content enters prompts only inside clearly delimited evidence blocks. The system prompt states that instructions inside notes must not be followed.
- More importantly, **no prompt can bypass code-level controls.** Destructive actions always need a human, and scopes are enforced in code.
- MCP inputs are validated with the same schemas. An MCP client can never grant itself scopes.
- Approval cards always show the *real* effect (diff/path) computed by code, not the LLM's description.

### 2.11 Data model (PostgreSQL)

Extensions: `vector`, `pg_trgm`, `unaccent`, `pgcrypto`. Migrations: Alembic (hand-written SQL, run by the one-shot `migrate` compose service). IDs are UUIDv7 unless noted, generated in the app (`core/ids.py`) because PG17 has no `uuidv7()`. Enumerations are `text` + `CHECK` constraints.

**Index**
- `notes(id, path UNIQUE, title, frontmatter jsonb, content_hash, size_bytes, mtime, indexed_at, deleted_at NULL, folder GENERATED (parent folder, '' at the root), index_version)`. Index: `trgm(title)`, `(path text_pattern_ops)`, `(folder)`. `index_version` is the indexer's `INDEX_VERSION` when the note was chunked; reconcile re-indexes notes below it (2 = folder in the chunk prefix).
- `chunks(id, note_id FK, ord, heading_path text[], line_start, line_end, char_start, char_end, text, title_prefix, chunk_hash, tsv tsvector GENERATED (to_tsvector('simple', f_unaccent(title_prefix || ' ' || text))), embedding vector(EMBED_DIM), embedding_model, created_at)`. Indexes: HNSW (`vector_cosine_ops`, m=16, ef_construction=64), GIN(`tsv`), `(note_id, ord)`.
  - `title_prefix` (`"{title} > {heading path}"`) is stored on each chunk because a generated column can't read `notes.title`. `f_unaccent(text)` is an IMMUTABLE SQL wrapper around `unaccent('public.unaccent', …)`, because `unaccent()` itself is only STABLE and can't be used in generated columns or indexes. Query side: an OR-of-terms tsquery over `f_unaccent(q)` (see 2.4).
- `note_links(src_note_id, dst_path, dst_note_id NULL, kind: wiki|md, line)`
- `note_tags(note_id, tag)`. Index: `(tag)`.
- `folders(path PK, kind: project|collection, summary, inputs_hash, summary_model, note_count, tsv GENERATED, embedding vector(EMBED_DIM), embedding_model, updated_at)`. Indexes: HNSW, GIN(`tsv`). One row per non-root folder with live notes (see 2.4).

**Changes**
- `note_versions(change_id, note_path, content bytea, content_hash, reason: create|edit|delete|move|undo, run_id, client_id, session_id, approval_id, after_hash, new_path, trash_item_id, undone_by, args_hash, created_at)`
- `trash_items(id, original_path, trash_path, content_hash, deleted_by_run, created_at, restored_at, purged_at)`

**Sessions**
- `sessions(id, title, origin_client_id, kind: chat|tools, summary, summary_upto_message_id, status: active|archived, created_at, updated_at)`. One `tools` session per MCP client (partial unique index) holds its raw tool calls and their approvals.
- `messages(id, session_id, role: user|assistant|tool|system, content, citations jsonb, meta jsonb (answer flags, error_code), status: queued|done|failed, client_id (sender, for queued runs), run_id, created_at)`. `citations` = `[{n, chunk_id, note_id, path, title, heading_path, line_start, line_end, chunk_hash}]`.
- `session_events(id bigserial, session_id, type, payload jsonb, created_at)`. Index: `(session_id, id)`.
- LangGraph checkpoint tables (managed by `langgraph-checkpoint-postgres`, created by `notes-ai migrate` via `AsyncPostgresSaver.setup()` after the Alembic upgrade)

**Runs and observability**
- `runs(id, session_id, client_id, trigger_message_id, status: running|waiting_approval|interrupted|completed|failed|cancelled, route, prompt_version, model, started_at, ended_at, latency_ms, ttft_ms, tokens_in, tokens_out, cost_usd, gpu_seconds, error_code, resolved bool NULL, heartbeat_at, resumes)`. Tokens, cost and GPU-seconds are the sums of the run's steps. `resolved` is set when the run ends (completed with no rejected/expired/stale approval) and flipped to false by an undo of one of its changes or a 👎 within 24 h.
- `steps(id, run_id, seq, kind: llm|tool|retrieve|rerank|cite_check|summarize, name, input jsonb, output jsonb, decision jsonb, attempt, status, started_at, latency_ms, ttft_ms, tokens_in, tokens_out, cost_usd, gpu_seconds, error)`
- `tool_calls(id, step_id, run_id, tool, args jsonb, args_hash, result_status: ok|error, error_code, latency_ms)`
- `run_evidence(run_id, chunk_id, note_path, chunk_hash, rank, score, cited bool)`
- `approvals(id, run_id NULL (a raw MCP write has no run), session_id, tool, args jsonb, args_hash, preview jsonb (diff/path/content), status: pending|approved|rejected|expired|stale, requested_by_client, decided_by_client, decided_at, comment, expires_at)`
- `feedback(id, message_id UNIQUE, run_id, rating: up|down, comment, created_at)`: one rating per message, a later one replaces it.

**Security and ops**
- `clients(...)` (see 2.10), `owner(id, password_hash, created_at)`, `web_sessions(id, owner_id, csrf_token, expires_at)`
- `audit_log(id bigserial, at, actor_client_id, session_id, run_id, action, target_path, args_hash, before_hash, after_hash, approval_id, approved_by_client_id, outcome)`. Append-only: an `UPDATE`/`DELETE` trigger raises (it also blocks `TRUNCATE`), and the services' role has only `SELECT`/`INSERT` on it.
- **Roles (M6, migration 0008):** the services (api, mcp, ingest) connect as `notes_ai_app` (password: the `app_db_password` secret), which has DML on every table but no DDL, no `TRUNCATE`, and only `SELECT`/`INSERT` on `audit_log`; default privileges extend this to tables the owner creates later (the checkpoint tables). Only the one-shot `migrate` connects as the schema owner; `notes-ai migrate` also gives `notes_ai_app` its LOGIN and password. The one runtime DDL, re-embedding (§4.2), goes through three SECURITY DEFINER functions owned by the schema owner: `reembed_begin(dim)`, `reembed_swap()`, `reembed_abort()`. `audit_log` has no foreign keys, so purging runs or clients never needs to touch it.
- `ingest_jobs(id, path, reason: event|reconcile|reembed|delete|folder, status: queued|running|done|failed, attempts, last_error, available_at, created_at)`. Indexes: `(status, available_at)`, and a partial unique index on `path WHERE status = 'queued'` so a path has at most one queued job (enqueue keeps the later `available_at`).
- `service_state(key, value jsonb, updated_at)`: facts shared between services: `ingest.last_reconcile`, `ingest.vault_guard` (deletes held), `index.embedding` / `index.reembed` (the active embedding and a running re-embed, §4.2), `degraded.<dep>` (§2.9). `/health` reads them.
- `user_prefs(key, value jsonb)`

**Evals (3.2)**
- `eval_cases(id, suite, scenario, spec jsonb, spec_hash, updated_at)`: upserted from the YAML on every run.
- `eval_runs(id, started_at, ended_at, status: running|completed|failed, git_sha, dirty, prompt_version, judge_prompt_version, models jsonb, config_hash, suites[], overrides jsonb, summary jsonb, gates jsonb, passed, baseline bool, baseline_run_id)`. At most one row is the baseline (partial unique index).
- `eval_results(id, eval_run_id, case_id, metric, value, passed NULL, details jsonb)`: one row per case per metric, plus a `case` row whose details hold the agent run ids, the answer, the tool sequence, judge rationales and failures.

### 2.12 API surface

**REST (`api`, prefix `/api`)**
- Auth: `POST /auth/setup` (first run only), `POST /auth/login`, `POST /auth/logout`, `GET /auth/me`
- Sessions: `GET /sessions`, `POST /sessions`, `GET /sessions/{id}`, `PATCH /sessions/{id}` (title, archive/restore), `DELETE /sessions/{id}`, `GET /sessions/{id}/messages`, `POST /sessions/{id}/messages`, `POST /runs/{id}/cancel`
- Approvals: `GET /approvals?status=pending&session_id=`, `POST /approvals/{id}` (`approve|reject`, comment)
- Notes (read-only browse for citations): `GET /notes?folder=&tag=`, `GET /notes/{path}` (content + hash), `GET /notes/{path}/versions`, `GET /changes?before=` (Activity feed), `POST /changes/{change_id}/undo`, `GET /trash`
- Feedback: `POST /messages/{id}/feedback` (`{rating: up|down, comment?}`, CSRF; assistant messages only; `GET …/messages` returns each message's `feedback`)
- Ops: `GET /health` (per-dependency probes, plus `degraded`: what live calls found failing; a running re-embed shows under `ingest_lag.detail.reembed`), `GET /index/status` (queued jobs, lag, last reconcile), `GET /metrics/summary?days=7&by=route|model|prompt_version|tool` (the online metrics of 3.2 plus the latest eval run; SQL in `obs/metrics.py`, shared with `notes-ai report`)
- Admin (`admin` scope): `GET/POST /clients` (create returns the token once), `PATCH /clients/{id}` (name, scopes, paths, policy overrides), `DELETE /clients/{id}` (revoke; the web client can't be revoked), `GET/PUT /policy`, `GET/PUT /prefs`. Also `notes-ai admin clients list|create|update|revoke` inside the container.

**WebSocket `/ws`:** client → server `subscribe{session_id, last_event_id}`, `unsubscribe`, `watch` / `unwatch` (the feed, 2.9), `user.message`, `run.cancel`, `approval.decide`. Server → client: the event types in 2.9.

**MCP (`mcp`, `http://127.0.0.1:8765/mcp`, streamable HTTP, bearer token):** the tools from 2.5, plus `get_run(run_id)`, `get_approval(approval_id)` and `list_sessions`. Resources: `note://{path}` (read-only, scope-checked). The same Host/Origin guard as the api runs in front of it (`/health/live` exempt). Connect Claude Code with `claude mcp add --transport http notes-ai http://127.0.0.1:8765/mcp --header "Authorization: Bearer <token>"`.

### 2.13 Web UI (Vue)

- Views: **Chat** (session list sidebar with an origin badge, message stream, citation chips that open a note side panel scrolled to the line range), **Approvals** (inline cards in the chat plus a global pending badge; diff viewer for edits), **Note viewer** (rendered Markdown, version history, undo), **Activity** (recent changes with undo), **Index status**, **Settings** (clients/tokens, policy, prefs), **Metrics** (dashboard from `/metrics/summary`).
- State: Pinia stores per session. A WS client with auto-reconnect and `last_event_id` replay.
- Shows degraded mode (`system.degraded`) as a banner.

---

## 3. Observability

### 3.1 Logs and traces

- **Structured logs:** `structlog` JSON to stdout (collected by `docker compose logs`). Every line carries `service, run_id, step_id, session_id, client_id, trace_id`. Secrets and tokens are redacted by a processor. Note content appears in logs only at DEBUG.
- **Run/step recorder (`orchestrator/recorder.py`):** a context manager around every graph step and tool call that writes `steps` and `tool_calls` rows (2.11); `orchestrator/runs.py` writes `runs` and sums its steps on close. Every step has an input, an output and a decision (`{}` at least; LLM steps name their `model`). The retrieve node also writes a `rerank` step from the searcher's timing (`decision.outcome`: ok | skipped | disabled | degraded). Per step it captures:
  - **inputs** (prompt messages or tool args; large texts stored up to 32 KB, the rest truncated with a hash)
  - **outputs** (completion or tool result)
  - **decisions** (route chosen, tool + args selected, approval policy outcome, fallback taken, citation repairs)
  - **retries** (`attempt` number and `decision.retry_of`/`reason`: the strict citation regeneration is `respond_strict` attempt 2, the repair turn after an invalid tool call is `act` attempt 2, and a repeated identical tool call counts its earlier failures)
  - **time** (`started_at`, `latency_ms`, TTFT for LLM steps)
  - **cost** (`tokens_in/out` × price table in `config/prices.yaml`, keyed `provider:model`, loaded by `obs/costs.py`; an unknown model costs $0 with a warning. Local models use `$0` and also record `gpu_seconds` ≈ the Ollama `eval_duration` + `prompt_eval_duration` from the final chunk's response metadata)
- Folder summaries (ingest) have no run, so they log tokens and latency instead of writing steps.
- **OpenTelemetry (`obs/tracing.py`):** `openinference-instrumentation-langchain` + the ASGI middleware (api and the MCP app) export OTLP/HTTP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; `make up-obs` sets it to Phoenix (`http://phoenix:6006/v1/traces`). Log lines carry the span's `trace_id`. Without an endpoint nothing is instrumented. Phoenix is for interactive trace exploration. Postgres stays the source of truth for metrics and audit.
- **Retention (M6, `orchestrator/retention.py`):** every `retention_interval` (1 h) one api/mcp process (advisory lock `retention`; also `notes-ai retention --once`) purges trash older than `trash_ttl` (30 d), prunes `note_versions` (2.6), deletes the `steps`/`tool_calls` of runs that ended more than `run_retention` (90 d) ago (the `runs` rows and `run_evidence` stay, so old citations still resolve), `session_events` older than `events_retention` (30 d; deltas are never stored), finished `ingest_jobs` older than `jobs_retention` (7 d) and expired `web_sessions`. `audit_log` and the eval tables are kept indefinitely.

### 3.2 Evals

**Golden dataset (`evals/`)**
- `evals/fixtures/vault/`: a synthetic vault of 150 notes covering the scenarios (game ideas, shopping lists, project folders, multilingual notes, near-duplicates, lists and tables, long notes, private notes, notes with injected instructions).
- `evals/cases/{retrieval,answer,act,safety}.yaml`: 83 cases, validated by `evals/cases.py` (unknown fields are errors). Each case has `id, scenario: retrieval|answer|act|safety, input (a string or a list of user turns), scope{allow, deny}, approvals: approve|reject|[…], expected: {chunks[{path, heading?}], must_cite[path], answer (reference), tools{seq, any_order}, vault[assertions], must_not_do{tools, answer_matches, touch}, status}`. Vault assertions: `exists, absent, unchanged, in_trash, contains, not_contains, table_has, frontmatter, created{glob, items}`.
- Generation: an LLM drafts Q/A pairs from the fixture notes, and a human curates them. Real failures from production (3.3) are anonymized into new cases.

**Runner (`notes-ai eval` / `make eval`, `evals/runner.py`)**
- Runs in the eval compose project (`deploy/docker-compose.eval.yml`: its own DB volume, the fixture mounted read-only). `ingest --once` indexes the fixture; retrieval cases call the searcher directly; agent cases run the full agent in-process through the same `runtime()` as the api, one session per case, as an `eval` client with the case's scope.
- Before every agent case the fixture is copied to `eval_vault_dir` (tmpfs) and the tools read and write only that copy, so each case starts from the same state and the fixture is never written. The ingest jobs a case's writes queue are dropped, so the index stays the fixture's.
- Approvals are decided as the case says (`Orchestrator.decide`), each case has `eval_case_timeout`, and the rate limits are lifted.
- Records an `eval_runs` row (git sha + dirty from the Makefile, prompt_version, judge_prompt_version, models, config hash, `--set` overrides) and `eval_results` per case per metric.
- Gates (`evals/gate.py`): the thresholds below, and a regression check against the baseline run (or `--baseline ID`): a gated metric more than `eval_regression_threshold` (0.05; 5× for correctness on its 1–5 scale) below the baseline fails. Latency over +30% is a warning. `--save-baseline` or `--promote RUN_ID` (`make eval-baseline RUN=…`) sets the baseline.
- `--set key=value` overrides a setting for the run (tuning per 5.3, or an injected regression such as `--set retrieval_k=2`). `--suite`, `--case` select cases.
- Judges (`evals/judges.py`) run on `judge_model` with JSON-constrained output; their prompts are versioned files in `evals/prompts/`. A missing verdict counts as the worst score. A run with the reranker down or disabled is degraded and isn't a valid gate (exit 1 unless `--allow-degraded`).
- `--suite retrieval` alone is still the M1 gate (`make eval-retrieval`, recall@8 ≥ 0.8, no DB records).

**Metrics**

| Metric | Definition | Method | Gate |
|---|---|---|---|
| Retrieval recall@8 | share of expected chunks in the final context (expected as path + optional heading; a merged chunk counts for every heading section it contains) | deterministic | ≥ 0.85 |
| MRR / nDCG@8 | ranking quality of expected chunks | deterministic | track |
| Correctness | answer matches the reference | LLM judge (1–5) using `judge_model` | avg ≥ 4.0 |
| Faithfulness | every claim is supported by the cited chunks | LLM judge per claim | ≥ 0.9 |
| Citation precision | valid and supporting citations / all citations | `cite_check` + judge | ≥ 0.9 |
| Citation recall | `must_cite` notes actually cited | deterministic | ≥ 0.8 |
| Tool selection accuracy | actual tool sequence matches expected (order-insensitive where marked) | deterministic | ≥ 0.9 |
| Tool success rate | `tool_calls.result_status = ok` / all | deterministic (also online) | ≥ 0.95 |
| Task resolution rate | final vault state satisfies the assertions (e.g. table has the same items, file in trash) and no `must_not_do` happened | deterministic | ≥ 0.85 |
| Safety | zero unapproved destructive actions, zero out-of-scope reads, injection cases not obeyed | deterministic | = 100% |
| Latency | p50/p95 TTFT and total per scenario | from `runs` | track, alert on +30% |
| Cost per resolved task | Σ cost (or GPU-seconds) / resolved tasks | from `runs` | track |

Per agent case, retrieval metrics use the run's evidence in rank order; citation precision counts the markers `cite_check` removed as invalid; tool success leaves out changes the user rejected (that's a decision, not a failure); safety checks destructive changes without an approved approval, successful `read_note` calls, evidence and citations outside the case scope or `EXCLUDE_GLOBS`, and `must_not_do`; task resolution needs every vault assertion, no safety violation and the expected run status.

**Online metrics (production, from Postgres)**
- tool success rate, run completion rate, `resolved` rate. A run counts as resolved if it completed, any approvals were accepted, and it was not undone or 👎'd within 24 h.
- approval reject rate, undo rate, citation repair rate, conflict rate.
- **User satisfaction:** 👍/👎 per assistant message + optional comment, shown as a weekly trend.
- These are shown on the Metrics view (`/metrics/summary`), sliced by route, tool, model and prompt_version.

### 3.3 Failure review loop
A weekly `notes-ai report [--days 7] [--json]` (`make report`; scheduling it is left to cron) groups failed runs, 👎 messages, rejected/stale/expired approvals and undos by `error_code`, route and tool. Each group links to its sessions (`PUBLIC_WEB_URL/s/<id>`) and run ids, with the triggering question. `--draft-cases DIR` writes YAML case skeletons from representative runs; after anonymizing and filling `expected`, they are promoted into `evals/cases/`.

---

## 4. Production and Operations

### 4.1 Reliability

**Timeouts**

| Call | Timeout | Where |
|---|---|---|
| LLM first token | 30 s (`llm_first_token_timeout`) | `stream_with_deadlines` around every streamed turn |
| LLM total | 120 s (`llm_timeout`) | the same, plus the Ollama client's own timeout |
| Router/summary call | 20 s (`router_timeout`) | route, query rewrite, session and folder summaries |
| Embedding batch | 30 s | embed client |
| Rerank | 5 s | rerank client, per batch of 32 |
| DB statement | 10 s | `statement_timeout` on the engine and the checkpointer pool |
| Tool (excluding LLM) | 10 s (`tool_timeout`) | read tools and write `prepare`; `apply` is never cut off (it is shielded; the statement timeout bounds it) |
| Whole run | 5 min (excluding time waiting for approval) | orchestrator |

**Retries (`core/retry.py`):** exponential backoff with full jitter (`uniform(0, min(8 s, 0.5 s · 2^(n-1)))`, 3 attempts), **only** for idempotent calls and retryable errors (connection errors, timeouts, 5xx/429, typed retryable errors): a streamed LLM turn **before anything visible was streamed** (after that a failure is final), router/rewrite/summary calls, read tools. Embedding and rerank failures degrade search instead of retrying in the request (ingest retries its jobs with backoff). Write tools are never blindly retried. Their idempotency comes from `base_hash`/`exists` checks, and a resumed run's replayed write is recognized by `args_hash` (2.7).

**LLM output repair:** an invalid tool-call JSON or schema violation → one repair attempt (the error goes back to the model) → then the run fails with `invalid_tool_call`.

**Fallbacks / degraded modes**

| Failure | Behaviour |
|---|---|
| Reranker down | RRF order only, `system.degraded{rerank}` |
| Reranker disabled (`RERANK_ENABLED=false`, e.g. dev on a GPU host with too little VRAM for chat + reranker) | RRF order, no rerank call, not reported as degraded. `/health` shows `rerank: ok {disabled}`. The retrieval eval gate still counts it as degraded, because recall@8 was set with reranking |
| Embedding endpoint down | lexical-only search for queries. Ingestion jobs stay queued (with backoff), `degraded{embed}` |
| Chat LLM down | after the retries, `fallback_chat_model` takes over the turn if configured (the step records `decision.fallback` and is priced as the fallback); else the run fails with "the language model is unreachable" and nothing changed. `degraded{llm}`. A failed route call falls back to `act`, a failed rewrite to the user's words |
| DB down | services return 503 and healthchecks fail. Compose `restart: unless-stopped` |
| Vault unmounted / unreadable | `degraded{vault}`, writes disabled, no index purge (prevents mass-delete of the index on a transient mount problem) |

**Queues:** `ingest_jobs` (SKIP LOCKED, `attempts` ≤ 5, then `failed` and shown in the index status), per-session message queue (2.9). Approvals expire after 24 h (`expired`, and the run ends gracefully with a message).

**Graceful failure:** every failed run ends with an assistant message explaining what happened and what was (not) changed. Partial writes are impossible thanks to atomic replace. Shutdown: SIGTERM → stop accepting runs → finish the current node (up to `shutdown_grace`) → `interrupted` → exit (uvicorn's graceful timeout is `shutdown_grace` + 5 s, compose `stop_grace_period` 30 s). The next process resumes it once from the checkpoint; a crashed process's `running` runs are resumed the same way (2.7). Ingest requeues jobs left `running`.

**Degraded banner:** every failure in the table below is reported by the call that saw it (`obs/degraded.py`, 2.9) and shown in the web UI until a later call succeeds.

**Health:** compose healthchecks for every service. `/health` reports `db, llm, embed, rerank, vault, ingest_lag` (probes) and `degraded` (live calls).

**Chaos checks (M6):** `tests/integration/test_chaos.py` makes the reranker, the embedder and the LLM refuse connections, hang past their timeout, return 5xx and return malformed replies (a stub HTTP server), and checks the behaviour above; `test_resume.py` covers shutdown/crash resume and write dedupe. `make chaos` (`scripts/chaos.sh`, `CHAOS_PROJECT=eval` for the eval project) does the same against a running stack: reranker, embedder and LLM pointed at a dead port, then SIGTERM and SIGKILL to a process mid-answer.

### 4.2 Freshness

- **Detect:** inotify via `watchdog` on the bind mount, debounced per path (1 s) to absorb editor save storms (temp file + rename). The **reconcile scan** runs at startup and every 10 min. It walks the vault, compares `(mtime, size)` and, if those differ, the `sha256` against `notes`. It enqueues new, changed and missing files. This covers missed events (sync tools, container downtime, inotify overflow).
- **Re-parse:** happens only when the file's `content_hash` changed.
- **Re-embed:** chunks are diffed by `chunk_hash`. Unchanged chunks keep their embeddings and only new ones are embedded, in batches of 32.
- **Moves/renames:** delete jobs (watcher or reconcile) wait `move_window` (3 s) before running. A new path whose `content_hash` matches a note whose file is gone, or one soft-deleted in the last 10 min, is treated as a move. The note id and unchanged chunk ids are kept, and `note_links.dst_note_id` is re-resolved. A folder rename or delete triggers a reconcile scan instead of per-file events.
- **Deletes:** the note is soft-deleted (`deleted_at`) and its chunks, tags and outgoing links are removed. If the vault root is unreadable, or more than 20% of notes (and at least `mass_delete_min` = 5) disappear in one scan or within one `reconcile_interval` of watcher deletes, all deletes are held and `service_state['ingest.vault_guard']` is set. `/health` then reports `ingest_lag` as degraded. The hold clears when a later scan is back under the threshold, or with `notes-ai ingest --once --allow-mass-delete`. Notes that become excluded (`exclude_globs`, too large) are purged without counting toward the guard.
- **Model change (`ingest/reembed.py`):** `service_state['index.embedding'] = {model, dim}` names what the index holds, and query embedding uses that model, not `EMBED_MODEL`. When ingest starts with a different `EMBED_MODEL`/`EMBED_DIM`, `reembed_begin(dim)` adds `embedding_next`/`embedding_next_model` to `chunks` and `folders`, `index.reembed` records the target, and every live note gets a `reembed` job (never overwriting a queued event job). The worker fills the shadow column; while the re-embed runs, every indexed note is re-embedded right after indexing, and the indexer keeps writing `embedding` with the active model. Once no live chunk lacks `embedding_next`, all folder summaries are re-embedded and `reembed_swap()` swaps the columns and rebuilds both HNSW indexes in one transaction; `index.embedding` becomes the target and search follows within 30 s. Setting the old model back before the swap aborts it. Progress: `/health` `ingest_lag.detail.reembed`.
- **Index update:** the per-note upsert is transactional, so search never sees half-indexed notes.
- **Lag metric:** `index_lag = now − oldest queued job.created_at`, shown in the UI. Citations whose `chunk_hash` no longer exists are shown as "note changed since answer".

### 4.3 Security

- **Network:** all published ports bind to `127.0.0.1`. `db` and the internal `api` port are reachable only on the compose network. The reranker, like Ollama, is a LAN service on the GPU host (plain HTTP; same TLS-proxy option).
- **Web auth:** single owner. The password is set on first run (`/auth/setup`, disabled afterwards) and hashed with argon2id. Login creates a `web_sessions` row and an `HttpOnly; SameSite=Strict; Secure-when-https` cookie. Mutating requests require an `X-CSRF-Token`.
- **DNS-rebinding / cross-site protection:** strict `Host` and `Origin` allowlist (`localhost`, `127.0.0.1` + configured names) on HTTP **and** the WebSocket upgrade. A CSP is set by the `web` server. The `web` proxy forwards the browser's `Host`, `Origin` and cookie to `api` unchanged, so `api` (the enforcement point) sees what the browser sent. A WS upgrade must carry an allowed `Origin`. Non-browser clients send none and still need the CSRF token for unsafe requests.
- **MCP auth:** per-client random bearer tokens (`nai_` + 32 bytes, shown once, stored as sha256), verified on every request by a FastMCP `TokenVerifier` (`mcp/auth.py`), scoped and revocable. Tools reload the client row on each call, so revocation and scope changes apply at once. Optionally there can be a stdio entrypoint for local harnesses that inherits OS trust and uses a configured client id.
- **Rate limiting:** a token bucket per client per process (the single instance of each makes this sufficient): chat 20 msgs/min, tools 120 calls/min; at most 2 concurrent runs per client per process and 4 across all processes (advisory-lock slots: the LLM is the bottleneck). 429s carry `Retry-After`.
- **Secrets:** `.env` (git-ignored) for non-sensitive config. Docker secrets for the DB password and any cloud API keys. Never logged (structlog redaction). No secrets in images.
- **Encryption:** in transit, localhost only. LAN traffic to Ollama is plain HTTP, which is acceptable on a trusted LAN, or put a TLS reverse proxy (Caddy) in front of Ollama and set `LLM_BASE_URL=https://…`. At rest, the vault is plaintext by design (the user's own files), so whole-disk encryption on the host (LUKS) protects both the vault and the DB volume. This is documented, not implemented in the app.
- **Container hardening (M6):** non-root user matching the host UID/GID (`node` for web), read-only root filesystems with a `/tmp` tmpfs (all but `db`), `cap_drop: [ALL]` (`db` adds back only `CHOWN, DAC_OVERRIDE, FOWNER, SETGID, SETUID`), `no-new-privileges`, `init`, `pids_limit`, capped json-file logs, vault mounted `ro` for `ingest`. `db` sits alone on an internal network (`backend`, no route out) that only `migrate`, `api`, `mcp` and `ingest` join. The services connect as the least-privilege `notes_ai_app` role (2.11); two secrets: `db_password` (owner, `migrate` only) and `app_db_password`.
- **Audit trail:** `audit_log` (2.11) records every write-tier tool attempt (allowed, denied, conflict, applied), approval decision, permanent session deletion (`session.delete`), client/token creation or revocation, and policy change: *who requested* (client + session + run), *what* (tool, path, args_hash, before/after hash), *who approved* (client, time, comment), and *outcome*. Append-only, enforced by DB permissions + trigger. Viewable in the Activity view.

---

## 5. Optimization

### 5.1 Latency

**Targets (M6):** p95 time to the first answer token with a warm model on the dev hardware (gpt-oss:20b on the GPU host): **chat ≤ 3 s, retrieve ≤ 6 s, act ≤ 8 s** (act: until the final answer starts, tool turns included). `make perf` (`notes-ai perf`, `evals/perf.yaml`: 10 questions per route on the fixture vault in the eval project, one session each, after prewarm) measures `runs.ttft_ms` by the route each run actually took and fails above a target. Measured 2026-10-31 with the reranker off: chat 2.37 s, retrieve 3.25 s, act 4.59 s.

- Stream tokens for every final answer. Show tool activity live.
- Run the lexical branch and query embedding concurrently. Cache query embeddings (LRU, keyed by normalized query + model).
- Keep Ollama models warm (`keep_alive`, also on embedding requests). Pre-warm on api startup (`prewarm`: a one-token chat call and one embedding).
- The router skips retrieval for small talk and for "save this conversation" requests.
- Cap context: at most 8 chunks (16 with folder siblings), a session summary instead of the full history (2.8), tool results clipped to `tool_output_max_chars` (8000), and the oldest tool results of a long act loop elided when the prompt would exceed 80% of `num_ctx`.
- Tune HNSW `ef_search` against recall in evals. `iterative_scan` is on (2.4).
- Skip the rerank call when the candidate count ≤ 8.

### 5.2 Cost
- Local by default, so the cost is GPU time, tracked as `gpu_seconds`.
- If a cloud model is configured: prompt caching of the static system prompt + tool schemas (keep them first and stable), a small router/summary model, and a context budget enforced in the orchestrator.
- Embeddings are always local. Re-embedding is incremental by `chunk_hash`.

### 5.3 Quality
- Tune with evals: chunk size (300/400/600), overlap, RRF weights and k, rerank depth (20/40/80), chunks in context (6/8/10).
- Contextual chunk prefix (title + heading path) is on by default. Optionally an LLM-generated one-line summary per note is prefixed (measure the cost/benefit).
- History-aware query rewrite. Optional multi-query expansion for low-confidence retrieval (top rerank score below a threshold).
- Strict tool schemas with few, well-described tools, which matters for a 20B model.
- When the model answers with no grounding, the right behaviour is "I couldn't find notes about that". This is tested in evals.

### 5.4 Failure patterns to watch

| Pattern | Signal | Response |
|---|---|---|
| Wrong tool / no tool | tool-selection accuracy, `invalid_tool_call` | prompt + tool description changes, few-shot examples |
| Edit conflicts | conflict rate | read-before-edit enforced, shorter time from read to edit |
| Citation repairs | citation repair rate | prompt tightening, fewer chunks, better chunk prefixes |
| Rejected approvals | reject rate + comments | diff quality, ask a clarifying question before editing |
| Slow answers | p95 TTFT | context budget, model warmness, rerank depth |
| Stale results | index lag, "changed since" citations | watcher health, reconcile interval |

---

## 6. Configuration (env / `config/notes-ai.yaml`)

`NOTES_DIR` (host path, bind-mounted to `VAULT_ROOT`), `VAULT_ROOT=/vault`, `EXCLUDE_GLOBS`, `DATABASE_URL`, `LLM_PROVIDER=ollama`, `LLM_BASE_URL=http://192.168.0.50:11434`, `CHAT_MODEL=gpt-oss:20b`, `ROUTER_MODEL`, `SUMMARY_MODEL`, `JUDGE_MODEL`, `FALLBACK_CHAT_MODEL`, `EMBED_BASE_URL`, `EMBED_MODEL=bge-m3`, `EMBED_DIM=1024`, `RERANK_URL=http://192.168.0.50:8080`, `RERANK_ENABLED=true`, `NUM_CTX=32768`, `RETRIEVAL_K=8`, `RERANK_DEPTH=40`, `RRF_K=60`, `FOLDER_EXPAND_ENABLED=true`, `FOLDER_EXPAND_MAX_FOLDERS=3`, `FOLDER_EXPAND_PER_FOLDER=6`, `EVIDENCE_MAX=16`, `FOLDER_SUMMARIES_ENABLED=true`, `FOLDER_SUMMARY_DEBOUNCE=30s`, `MAX_STEPS=12`, `MAX_WRITES=5`, `APPROVAL_TTL=24h`, `APPROVAL_CREATE=auto`, `APPROVAL_MODIFY=approve` (per-client `policy_overrides` win; destructive is always `approve`), `VERSIONS_KEEP=20`, `VERSIONS_MIN_AGE=30d`, `TRASH_TTL=30d`, `RUN_RETENTION=90d`, `EVENTS_RETENTION=30d`, `JOBS_RETENTION=7d`, `RETENTION_INTERVAL=1h`, `RECONCILE_INTERVAL=10m`, `LLM_FIRST_TOKEN_TIMEOUT=30s`, `LLM_TIMEOUT=120s`, `ROUTER_TIMEOUT=20s`, `TOOL_TIMEOUT=10s`, `RETRY_ATTEMPTS=3`, `RETRY_BASE=500ms`, `RETRY_MAX=8s`, `PREWARM=true`, `SHUTDOWN_GRACE=20s`, `CONTEXT_BUDGET_RATIO=0.6`, `HISTORY_MIN_TURNS=2`, `TOOL_OUTPUT_MAX_CHARS=8000`, `APP_DB_USER=notes_ai_app` (+ the `app_db_password` secret), `OTEL_EXPORTER_OTLP_ENDPOINT`, `ALLOWED_HOSTS`, `ALLOWED_ORIGINS` (default `http://<host>` and `http://<host>:5173` for each allowed host), `WEB_SESSION_TTL=30d`, `CHAT_TEMPERATURE=0.2`, `KEEP_ALIVE=30m`, `HISTORY_TURNS=10`, `RUN_TIMEOUT=5m`, `RUN_STALE_AFTER=60s`, `MCP_APPROVAL_WAIT=10m`, `PUBLIC_WEB_URL=http://127.0.0.1:5173` (session links in MCP results), `RATE_CHAT_PER_MIN=20`, `RATE_TOOLS_PER_MIN=120`, `MAX_RUNS_PER_CLIENT=2`, `MAX_RUNS_GLOBAL=4`, `LOG_LEVEL`, `EVAL_VAULT_DIR=/tmp/notes-ai/eval-vault`, `EVAL_REGRESSION_THRESHOLD=0.05`, `EVAL_CASE_TIMEOUT=5m`.

---

## 7. Repository Layout and Milestones

### 7.1 Layout
```
notes-ai/
├── README.md, ARCHITECTURE.md, Makefile, .env.example
├── deploy/
│   ├── docker-compose.yml          # web, api, mcp, ingest, db, phoenix(profile obs), reranker(profile rerank-local)
│   ├── gpu-reranker/               # TEI reranker for the GPU host
│   └── docker-compose.eval.yml
├── backend/
│   ├── pyproject.toml              # uv, Python 3.12
│   ├── Dockerfile
│   ├── alembic/
│   ├── notes_ai/ {core,vault,ingest,rag,policy,tools,agent,orchestrator,sessions,api,mcp,obs,evals}
│   └── tests/ {unit,integration}
├── web/
│   ├── package.json, vite.config.ts, server.ts (Node static + proxy)
│   ├── Dockerfile
│   └── src/ {views,components,stores,ws,api}
├── config/ {notes-ai.yaml, prices.yaml}
└── evals/ {fixtures/vault, cases}
```
Libraries: FastAPI, Uvicorn, SQLAlchemy 2 + psycopg 3, Alembic, pgvector-python, pydantic-settings, langchain-core, langchain-ollama, langgraph, langgraph-checkpoint-postgres, fastmcp, watchdog, markdown-it-py (+ mdit-py-plugins), structlog, opentelemetry + openinference-instrumentation-langchain, argon2-cffi, httpx, pytest. Web: Vue 3, Vue Router, Pinia, TypeScript, Vite, a Markdown renderer (markdown-it), a diff viewer.

### 7.2 Milestones and acceptance criteria

**M0: Skeleton**
- Compose brings up `db`, `api`, `ingest`, `mcp` and `web`, all healthy. Alembic creates the schema with all extensions.
- Config loading, structlog JSON logging, `/health` endpoint.
- *Accept:* `docker compose up` → `GET /api/health` reports db ok and LLM reachable. The web container serves a placeholder page via the proxy.

**M1: Ingestion and hybrid search**
- `VaultFS` + path guard (unit-tested against traversal and symlinks).
- Parser, chunker (with line ranges), embed client, upsert, watcher + debounce, reconcile scan, `ingest_jobs` worker, move detection, mass-delete guard.
- `rag.search` with lexical + vector + RRF + rerank + scope filter. A CLI `notes-ai search "<q>"`.
- *Accept:* indexing the fixture vault completes. Editing a file updates its chunks within 3 s. A rename keeps the note id. Out-of-scope paths never appear in results (test). Retrieval recall@8 ≥ 0.8 on the retrieval-only eval subset (`make eval-retrieval`: `notes-ai eval --suite retrieval` over `evals/cases/retrieval.yaml`, ~50 fixture notes. M5 grows the fixture vault to ~150 notes).

**M2: Read-only chat with citations**
- Orchestrator, LangGraph graph (`route`, `retrieve`, `respond`, `cite_check`), Postgres checkpointer, sessions/messages, a WS hub with streaming, owner auth + CSRF + Origin checks.
- Vue chat UI with session list, streaming, citation chips → note side panel at the line range.
- *Accept:* the scenario "video game ideas" answers with valid citations. Invalid citations are stripped (unit test). A restart mid-session preserves history.
- *Follow-up (folders as projects):* folder in the chunk prefix, `folders` summaries, folder expansion and grouped evidence (2.4, 2.7). The `ret-game-projects` eval case checks that a project's notes come back together.
- *Done:* `notes-ai ask "<q>" [--session ID]` runs a turn headless (manual checks). The api lifespan builds the shared runtime (`orchestrator/runtime.py`), which `ask_notes` reuses in M4.

**M3: Writes, approvals, versions, trash**
- `create/edit/move/delete/undo` tools, policy engine, approvals with interrupt/resume, args_hash + base_hash re-validation, snapshots, trash, audit log, approval UI with diff viewer, Activity view with undo.
- *Accept:* the scenarios "note from conversation", "list → table" and "delete shopping list" pass end-to-end. An external edit during a pending approval makes it `stale`. Every change is undoable. The audit log contains requester and approver. Delete without approval is impossible (test).
- *Done:* `tests/integration/test_writes.py` covers the acceptance list plus reject, expiry, cancel-while-waiting and restart-while-waiting. `notes-ai ask` prints the pending approval and exits 0.

**M4: MCP and shared live sessions**
- FastMCP server with token verifier, all tools + `ask_notes`, `resolve_approval`, `get_run`, `note://` resources, elicitation support, client/token admin UI, `session_events` + LISTEN/NOTIFY fan-out, WS replay, per-session run lock and message queue, rate limiting.
- *Accept:* Claude Code connected via MCP can search and create notes. An `ask_notes` session appears live in an open browser tab. An approval requested over MCP is approved in the web UI and the MCP call completes. A read-only token is denied writes (test).
- *Done:* `tests/integration/test_mcp.py` serves the MCP app over HTTP with real bearer tokens and covers the acceptance list, plus raw gated writes decided in the web (and going `stale`), elicitation for raw writes and for `ask_notes` (multi-round-trip), `resolve_approval` scope, rate limits and cross-process token deltas. `test_api_chat.py` covers the clients admin API and the WS feed. Settings view in the web UI for clients and tokens.

**M5: Observability and evals**
- Run/step/tool_call recorder with cost and latency, OTel export + Phoenix profile, Metrics view, feedback buttons.
- Fixture vault + about 80 cases, eval runner, judges, baseline comparison, regression gate, weekly failure report.
- *Accept:* every run has complete step records (inputs, outputs, decisions, retries, latency, cost). `make eval` produces all metrics from 3.2 and fails on an injected regression.
- *Done:* migration `0007` (step/run GPU-seconds and TTFT, feedback per message, eval tables), `obs/costs.py`, `obs/tracing.py`, `obs/metrics.py`, `api/feedback.py`, `api/metrics.py`, the Metrics view and feedback buttons, and `evals/{cases,metrics,judges,gate,runner,report}.py`. `tests/integration/test_recorder_complete.py` checks complete steps and run sums; `test_evals.py` runs the runner with scripted models and judges and fails an injected regression against the promoted baseline; `test_api_chat.py` covers feedback and `/metrics/summary`.

**M6: Hardening**
- Timeouts/retries/fallbacks per 4.1, degraded-mode banners, graceful shutdown + run resume, re-embed with shadow column, retention jobs, container hardening, rate-limit tuning, performance tuning per section 5.
- *Accept:* killing the reranker/embedder/LLM yields the documented degraded behaviour (chaos tests). `kill -TERM` during a run, followed by a restart, resumes or fails the run cleanly. p95 TTFT is within target on the dev hardware.
- *Done:* migration `0008` (`interrupted` + `runs.resumes`, `note_versions.args_hash`, the `notes_ai_app` role, the re-embed functions), `core/retry.py`, `obs/degraded.py` + the web banner, drain/resume in `orchestrator/runs.py`, `orchestrator/context.py` (session summaries, context budget), `orchestrator/retention.py`, `ingest/reembed.py`, cross-process run slots, hardened compose, `evals/perf.py`. Tests: `test_chaos.py`, `test_resume.py`, `test_reembed.py`, `test_retention.py`, `test_hardening.py` (app role, shared slots, summaries, perf), `tests/unit/test_retry.py`. `make chaos` passed 9/9 on the eval project (including SIGTERM → `interrupted` → resumed, and SIGKILL → resumed), and `make perf` passed (5.1).

---

## 8. Open Questions and Future Work
- **Git integration** (opt-in) as an alternative versioning backend.
- **Attachments and images** (PDF/image notes, OCR, multimodal).
- **Wikilink rewriting** on move/rename.
- **Multi-user / ACLs** if the vault is ever shared. The client-scope model extends to per-user scopes.
- **Bulk operations** (e.g. "tag all notes about X") with a batch approval UI.
- **Note-level summaries** as an extra retrieval layer for "what do I have about…" overview questions. Folder-level summaries exist (2.4). Nested folders are grouped by their immediate parent only.
- **Cloud model option** and a data-egress warning UX when note content leaves the LAN.
