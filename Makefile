COMPOSE := docker compose --env-file .env -f deploy/docker-compose.yml
EVAL_COMPOSE := $(COMPOSE) -f deploy/docker-compose.eval.yml
GIT_SHA := $(shell git rev-parse --short HEAD 2>/dev/null)
GIT_DIRTY := $(shell test -n "$$(git status --porcelain 2>/dev/null)" && echo true || echo false)
SECRET  := deploy/secrets/db_password.txt
APP_SECRET := deploy/secrets/app_db_password.txt

.PHONY: init up up-obs down logs ps migrate build test test-unit test-integration lint fmt web-dev api-dev eval eval-baseline eval-retrieval report search chaos perf retention

## First-time setup: .env from the example (with your UID/GID) and random DB passwords: the
## schema owner's (migrate) and the services' least-privilege role's (notes_ai_app).
init:
	@test -f .env || { sed -e "s/^HOST_UID=.*/HOST_UID=$$(id -u)/" -e "s/^HOST_GID=.*/HOST_GID=$$(id -g)/" .env.example > .env; echo "created .env (edit NOTES_DIR)"; }
	@for f in $(SECRET) $(APP_SECRET); do test -f $$f || { mkdir -p deploy/secrets; chmod 700 deploy/secrets; \
		python3 -c "import secrets; print(secrets.token_urlsafe(32), end='')" > $$f; \
		chmod 644 $$f; echo "created $$f"; }; done

up: init
	$(COMPOSE) up -d --build

up-dev: init
	$(COMPOSE) up --build

up-obs: init
	OTEL_EXPORTER_OTLP_ENDPOINT=http://phoenix:6006/v1/traces $(COMPOSE) --profile obs up -d --build

down:
	$(COMPOSE) --profile obs down

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps

build:
	$(COMPOSE) build

migrate:
	$(COMPOSE) run --rm migrate

test: test-unit

test-unit:
	cd backend && uv run pytest tests/unit

# Needs a scratch Postgres with pgvector, e.g.
#   TEST_DATABASE_URL=postgresql://notes_ai:pw@127.0.0.1:55432/notes_ai make test-integration
test-integration:
	cd backend && uv run pytest tests/integration

lint:
	cd backend && uv run ruff check . && uv run ruff format --check .
	cd web && npm run typecheck

fmt:
	cd backend && uv run ruff check --fix . && uv run ruff format .

web-dev:
	cd web && npm run dev

## Full eval (§3.2): index the fixture vault in the eval project, run every case through the
## agent and the judges, gate vs the baseline. Extra flags: make eval EVAL_ARGS="--set retrieval_k=2"
eval: init
	$(EVAL_COMPOSE) build migrate
	$(EVAL_COMPOSE) up -d --wait db $(if $(findstring rerank-local,$(COMPOSE_PROFILES)),reranker)
	$(EVAL_COMPOSE) run --rm migrate
	$(EVAL_COMPOSE) run --rm --no-deps ingest ingest --once
	$(EVAL_COMPOSE) run --rm --no-deps -e GIT_SHA=$(GIT_SHA) -e GIT_DIRTY=$(GIT_DIRTY) api \
		eval --suite all --cases /app/evals/cases --wait-deps 900 $(EVAL_ARGS)

## Make an eval run the baseline: make eval-baseline RUN=<eval run id>
eval-baseline:
	$(EVAL_COMPOSE) run --rm --no-deps api eval --promote $(RUN)

## Weekly failure review of the dev stack (§3.3): make report [DAYS=7]
report:
	$(COMPOSE) exec api notes-ai report --days $(or $(DAYS),7)

## Index the fixture vault in the eval project and gate on retrieval recall@8.
## Needs Ollama bge-m3 and the reranker at RERANK_URL (GPU host, deploy/gpu-reranker/).
eval-retrieval: init
	$(EVAL_COMPOSE) build migrate
	$(EVAL_COMPOSE) up -d --wait db $(if $(findstring rerank-local,$(COMPOSE_PROFILES)),reranker)
	$(EVAL_COMPOSE) run --rm migrate
	$(EVAL_COMPOSE) run --rm --no-deps ingest ingest --once
	$(EVAL_COMPOSE) run --rm --no-deps api eval --suite retrieval --cases /app/evals/cases --wait-deps 900

## Search the dev index: make search Q="video game ideas"
search:
	$(COMPOSE) exec api notes-ai search $(Q)

## Chaos check of the running dev stack (M6): reranker, embedder and LLM down, then SIGTERM
## during a run. Restores the stack at the end. See scripts/chaos.sh.
chaos:
	./scripts/chaos.sh

## p95 time-to-first-token per route on the eval project (fixture vault), gated on the targets
## in evals/perf.yaml (chat ≤ 3 s, retrieve ≤ 6 s, act ≤ 8 s with a warm model).
perf: init
	$(EVAL_COMPOSE) build migrate
	$(EVAL_COMPOSE) up -d --wait db
	$(EVAL_COMPOSE) run --rm migrate
	$(EVAL_COMPOSE) run --rm --no-deps ingest ingest --once
	$(EVAL_COMPOSE) run --rm --no-deps api perf --cases /app/evals/perf.yaml $(PERF_ARGS)

## Run the retention jobs once on the dev stack (they also run hourly in api/mcp).
retention:
	$(COMPOSE) exec api notes-ai retention --once
