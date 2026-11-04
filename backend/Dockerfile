# One image for every Python service: `notes-ai api|mcp|ingest|migrate|...`.
FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
# bge-m3 tokenizer for chunk sizing (§2.4), baked in so containers never download at runtime.
# (Not `ADD --chmod`: BuildKit applies that mode to the parent dirs it creates as well.)
ADD https://huggingface.co/BAAI/bge-m3/resolve/main/tokenizer.json /app/models/bge-m3/tokenizer.json
RUN chmod 644 /app/models/bge-m3/tokenizer.json
COPY alembic.ini ./
COPY alembic ./alembic
COPY notes_ai ./notes_ai
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

FROM python:3.12-slim-bookworm
RUN groupadd --gid 10001 notes && useradd --uid 10001 --gid notes --no-create-home notes
WORKDIR /app
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NOTES_AI_CONFIG=/app/config/notes-ai.yaml \
    EMBED_TOKENIZER=/app/models/bge-m3/tokenizer.json
USER notes
ENTRYPOINT ["notes-ai"]
