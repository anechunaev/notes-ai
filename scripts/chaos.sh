#!/usr/bin/env bash
# Chaos check of the running dev stack (M6 acceptance, §4.1). Run from the repo root with the
# stack up (`make up`); it restores the api container when done.
#   1. reranker down → answers still come, flagged `degraded: [rerank]`; /api/health shows it
#   2. embedder down → lexical-only search, flagged `degraded: [embed]`
#   3. LLM down      → the run fails cleanly with "the language model is unreachable"
#   4. SIGTERM to a process running an answer → the run is `interrupted`, then the api resumes it
#   5. SIGKILL (a crash) → the run is orphaned `running`, then the api resumes or fails it
# "Down" means pointed at a closed port in an override file; nothing on the GPU host is touched.
# CHAOS_PROJECT=eval runs it on the eval project instead (fixture vault, its own DB; web :15173).
set -euo pipefail

COMPOSE=(docker compose --env-file .env -f deploy/docker-compose.yml)
WEB=http://127.0.0.1:5173
if [ "${CHAOS_PROJECT:-dev}" = eval ]; then
  COMPOSE+=(-f deploy/docker-compose.eval.yml)
  WEB=http://127.0.0.1:15173
fi
QUESTION="Do I have notes about video game ideas?"
DEAD="http://127.0.0.1:9"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
pass=0
fail=0

ok() { echo "  ok   $*"; pass=$((pass + 1)); }
bad() { echo "  FAIL $*"; fail=$((fail + 1)); }

pg_user=$(grep -E '^POSTGRES_USER=' .env | cut -d= -f2-)
pg_db=$(grep -E '^POSTGRES_DB=' .env | cut -d= -f2-)
sql() { "${COMPOSE[@]}" exec -T db psql -U "${pg_user:-notes_ai}" -d "${pg_db:-notes_ai}" -tAc "$1"; }

api_with() {  # recreate the api container with extra environment (none: back to normal)
  local files=()
  if [ $# -gt 0 ]; then
    { echo "services:"; echo "  api:"; echo "    environment:"
      for kv in "$@"; do echo "      ${kv%%=*}: \"${kv#*=}\""; done; } > "$TMP/override.yml"
    files=(-f "$TMP/override.yml")
  fi
  "${COMPOSE[@]}" "${files[@]}" up -d --no-deps --force-recreate --wait api >/dev/null 2>&1
}

ask_json() {  # the pretty-printed result, without the JSON log lines around it
  "${COMPOSE[@]}" exec -T api notes-ai ask --json "$QUESTION" 2>/dev/null \
    | sed -n '/^{$/,/^}$/p' || true
}

json_get() {  # json_get '<python expression on d>' < json
  python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"
}

health_degraded() {
  curl -s $WEB/api/health | json_get "sorted((d.get('degraded') or {}).keys())"
}

run_status() {  # status, error code and resumes of the newest run
  sql "SELECT status || ' ' || coalesce(error_code, '-') || ' resumes=' || resumes
       FROM runs ORDER BY started_at DESC LIMIT 1"
}

ask_pid() {  # pid of `notes-ai ask` inside the api container
  "${COMPOSE[@]}" exec -T api python -c "
import os
for p in os.listdir('/proc'):
    if p.isdigit():
        try:
            cmd = open(f'/proc/{p}/cmdline', 'rb').read().split(b'\\0')
        except OSError:
            continue
        if b'ask' in cmd and any(c.endswith(b'notes-ai') for c in cmd):
            print(p)
"
}

start_long_run() {  # start an answer in the background; return once its graph is past `route`
  local before
  before=$(sql "SELECT now()")
  "${COMPOSE[@]}" exec -d api notes-ai ask "Summarize everything I wrote about my game projects."
  for _ in $(seq 1 60); do
    if [ -n "$(sql "SELECT 1 FROM runs r JOIN session_events e ON e.payload->>'run_id' = r.id::text
                    WHERE r.started_at > '$before' AND r.status = 'running'
                      AND e.type = 'run.step' LIMIT 1")" ]; then
      return 0
    fi
    sleep 1
  done
  return 1
}

signal_ask() {  # signal_ask TERM|KILL
  local pid
  pid=$(ask_pid | head -1)
  [ -n "$pid" ] || return 1
  "${COMPOSE[@]}" exec -T api python -c "import os, signal; os.kill($pid, signal.SIG$1)"
}

wait_status() {  # wait_status <pattern>: until the newest run's status matches (≤ 3 min)
  for _ in $(seq 1 36); do
    st=$(run_status)
    # shellcheck disable=SC2053
    [[ "$st" == $1 ]] && return 0
    sleep 5
  done
  return 1
}

echo "== baseline"
"${COMPOSE[@]}" ps --status running api >/dev/null || { echo "start the stack first (make up)"; exit 2; }

echo "== 1. reranker down"
api_with RERANK_ENABLED=true RERANK_URL=$DEAD
out=$(ask_json)
deg=$(echo "$out" | json_get "(d.get('answer') or {}).get('meta', {}).get('degraded')")
[[ "$deg" == *rerank* ]] && ok "answer flagged degraded: $deg" || bad "answer not flagged: $deg"
[[ "$(health_degraded)" == *rerank* ]] && ok "/api/health degraded: rerank" || bad "/api/health doesn't show rerank"

echo "== 2. embedder down"
api_with EMBED_BASE_URL=$DEAD PREWARM=false
out=$(ask_json)
deg=$(echo "$out" | json_get "(d.get('answer') or {}).get('meta', {}).get('degraded')")
[[ "$deg" == *embed* ]] && ok "answer flagged degraded: $deg" || bad "answer not flagged: $deg"
[[ "$(echo "$out" | json_get "(d.get('answer') or {}).get('status')")" == done ]] \
  && ok "answered from lexical search" || bad "no answer"

echo "== 3. LLM down"
api_with LLM_BASE_URL=$DEAD PREWARM=false RETRY_BASE=100ms
out=$(ask_json)
content=$(echo "$out" | json_get "(d.get('answer') or {}).get('content', '')")
[[ "$content" == *"language model is unreachable"* ]] && ok "clean failure: $content" \
  || bad "unexpected answer: $content"
[[ "$(health_degraded)" == *llm* ]] && ok "/api/health degraded: llm" || bad "/api/health doesn't show llm"

echo "== restore"
api_with
"${COMPOSE[@]}" exec -T api notes-ai ask "$QUESTION" >/dev/null 2>&1 || true

echo "== 4. SIGTERM during a run"
if start_long_run && signal_ask TERM; then
  wait_status "interrupted*" && ok "stopped at a node boundary: $(run_status)" \
    || bad "not interrupted: $(run_status)"
  wait_status "completed - resumes=1" && ok "resumed by the api: $(run_status)" \
    || bad "not resumed: $(run_status)"
else
  bad "couldn't catch a running answer"
fi

echo "== 5. crash (SIGKILL) during a run"
if start_long_run && signal_ask KILL; then
  echo "  after KILL: $(run_status) (the api resumes it after run_stale_after)"
  wait_status "completed - resumes=1" && ok "resumed by the api: $(run_status)" \
    || bad "not resumed: $(run_status)"
else
  bad "couldn't catch a running answer"
fi

echo "== $pass passed, $fail failed"
[ "$fail" -eq 0 ]
