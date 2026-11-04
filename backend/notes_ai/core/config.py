"""Settings from env > .env > Docker secrets > config/notes-ai.yaml > defaults (ARCHITECTURE §6)."""

import os
import re
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SECRETS_DIR = Path("/run/secrets")

_DURATION_RE = re.compile(r"^\s*(\d+)\s*(ms|s|m|h|d)?\s*$")
_DURATION_UNITS = {"ms": "milliseconds", "s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_duration(value: Any) -> Any:
    """Accept '24h', '10m', '30d', '500ms', bare seconds, or anything pydantic's timedelta takes."""
    if isinstance(value, int | float):
        return timedelta(seconds=value)
    if isinstance(value, str) and (m := _DURATION_RE.match(value)):
        amount, unit = int(m.group(1)), m.group(2) or "s"
        return timedelta(**{_DURATION_UNITS[unit]: amount})
    return value


def split_csv(value: Any) -> Any:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]
CsvList = Annotated[list[str], NoDecode, BeforeValidator(split_csv)]


def config_file() -> Path:
    return Path(os.environ.get("NOTES_AI_CONFIG", REPO_ROOT / "config" / "notes-ai.yaml"))


def prices_file() -> Path:
    """`prices.yaml` sits next to the config file (§3.1)."""
    return config_file().with_name("prices.yaml")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        extra="ignore",
        secrets_dir=SECRETS_DIR if SECRETS_DIR.is_dir() else None,
    )

    # Vault
    vault_root: Path = Path("/vault")
    exclude_globs: CsvList = Field(default_factory=list)
    max_note_bytes: int = 1_000_000

    # Database. DATABASE_URL wins; else it is built from POSTGRES_* + the db_password secret.
    database_url: SecretStr | None = None
    postgres_host: str = "db"
    postgres_port: int = 5432
    postgres_user: str = "notes_ai"
    postgres_db: str = "notes_ai"
    db_password: SecretStr | None = None
    db_statement_timeout: Duration = timedelta(seconds=10)
    # The services connect as this least-privilege role (§2.11); `notes-ai migrate` (as the
    # schema owner) gives it LOGIN with `app_db_password` (the `app_db_password` secret).
    app_db_user: str = "notes_ai_app"
    app_db_password: SecretStr | None = None

    # Models
    llm_provider: str = "ollama"
    llm_base_url: str = "http://192.168.0.50:11434"
    chat_model: str = "gpt-oss:20b"
    router_model: str | None = None
    summary_model: str | None = None
    judge_model: str | None = None
    fallback_chat_model: str | None = None
    embed_base_url: str | None = None
    embed_model: str = "bge-m3"
    embed_dim: int = 1024
    # Tokenizer for chunk sizing: a tokenizer.json path (baked into the image) or an HF repo id.
    embed_tokenizer: str = "BAAI/bge-m3"
    embed_batch_size: int = 32
    embed_timeout: Duration = timedelta(seconds=30)
    rerank_url: str = "http://192.168.0.50:8080"
    # Off: search uses RRF order and never calls the reranker (not reported as degraded).
    rerank_enabled: bool = True
    rerank_timeout: Duration = timedelta(seconds=5)
    num_ctx: int = 32768
    chat_temperature: float = 0.2
    keep_alive: str = "30m"
    # Timeouts and retries (§4.1). Retries (full-jitter backoff) only for idempotent calls and
    # retryable errors; an answer is retried only before its first token.
    llm_first_token_timeout: Duration = timedelta(seconds=30)
    llm_timeout: Duration = timedelta(seconds=120)
    router_timeout: Duration = timedelta(seconds=20)  # route, query rewrite, summaries
    tool_timeout: Duration = timedelta(seconds=10)  # read tools and write `prepare`
    retry_attempts: int = 3
    retry_base: Duration = timedelta(seconds=0.5)
    retry_max: Duration = timedelta(seconds=8)
    # Load the chat and embedding models when the api starts (§5.1).
    prewarm: bool = True

    # Chunking
    chunk_max_tokens: int = 400
    chunk_overlap: float = 0.12

    # Ingestion
    ingest_debounce: Duration = timedelta(seconds=1)
    # A delete is held this long so that the create half of a rename can claim the note id.
    move_window: Duration = timedelta(seconds=3)
    # Deletes are held when more than this share of notes vanish at once (and at least the floor).
    mass_delete_ratio: float = 0.2
    mass_delete_min: int = 5
    # Folder summaries (§2.4): an LLM call per changed folder, after this quiet period.
    folder_summaries_enabled: bool = True
    folder_summary_debounce: Duration = timedelta(seconds=30)

    # Retrieval
    retrieval_k: int = 8
    rerank_depth: int = 40
    rrf_k: int = 60
    rerank_min_candidates: int = 8
    max_chunks_per_note: int = 3
    # Folder expansion: the folders of the top chunks (and matching folder summaries) pull in
    # the opening chunk of each sibling note, so a project is answered as a whole.
    folder_expand_enabled: bool = True
    folder_expand_max_folders: int = 3
    folder_expand_per_folder: int = 6
    evidence_max: int = 16

    # Agent limits and retention
    max_steps: int = 12
    max_writes: int = 5
    approval_ttl: Duration = timedelta(hours=24)
    # Default approval policy per tier (§1.4). Clients can override these; destructive can't be
    # relaxed by anything.
    approval_create: Literal["auto", "approve"] = "auto"
    approval_modify: Literal["auto", "approve"] = "approve"
    # Retention (§2.6, §3.1), applied by orchestrator/retention.py every `retention_interval`.
    versions_keep: int = 20  # versions per note kept regardless of age…
    versions_min_age: Duration = timedelta(days=30)  # …and younger ones are kept too
    trash_ttl: Duration = timedelta(days=30)
    run_retention: Duration = timedelta(days=90)  # step records; runs and evidence stay
    events_retention: Duration = timedelta(days=30)
    jobs_retention: Duration = timedelta(days=7)  # finished ingest jobs
    retention_interval: Duration = timedelta(hours=1)
    reconcile_interval: Duration = timedelta(minutes=10)

    # Chat
    run_timeout: Duration = timedelta(minutes=5)
    history_turns: int = 10  # user/assistant pairs passed verbatim to the model
    # `running` with no heartbeat this long: its process died, so the run is resumed (once).
    run_stale_after: Duration = timedelta(seconds=60)
    # SIGTERM: runs stop at the next graph step and are resumed by the next process.
    shutdown_grace: Duration = timedelta(seconds=20)
    # Context budget (§2.8, §5.1): history beyond this share of num_ctx is summarized.
    context_budget_ratio: float = 0.6
    history_min_turns: int = 2
    tool_output_max_chars: int = 8000  # per tool result the model sees

    # MCP and rate limits (§2.9, §4.3). Limits are per process (api and mcp each enforce them).
    mcp_approval_wait: Duration = timedelta(
        minutes=10
    )  # an MCP call waits this long for a decision
    public_web_url: str = "http://127.0.0.1:5173"  # links to sessions in MCP results
    rate_chat_per_min: int = 20
    rate_tools_per_min: int = 120
    max_runs_per_client: int = 2
    max_runs_global: int = 4

    # Ops
    health_check_timeout: Duration = timedelta(seconds=3)
    ingest_heartbeat_file: Path = Path("/tmp/notes-ai/ingest.heartbeat")
    ingest_heartbeat_interval: Duration = timedelta(seconds=10)

    # Observability and security
    otel_exporter_otlp_endpoint: str | None = None
    allowed_hosts: CsvList = Field(default_factory=lambda: ["localhost", "127.0.0.1"])
    # Browser origins allowed on HTTP and the WS upgrade. Empty: http://<host>[:5173] per host.
    allowed_origins: CsvList = Field(default_factory=list)
    web_session_ttl: Duration = timedelta(days=30)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Evals (§3.2): the runner copies the fixture vault here before every case.
    eval_vault_dir: Path = Path("/tmp/notes-ai/eval-vault")
    # A gated metric that drops more than this below the baseline fails the run (correctness,
    # on its 1–5 scale, uses 5× this).
    eval_regression_threshold: float = 0.05
    eval_case_timeout: Duration = timedelta(minutes=5)

    @model_validator(mode="after")
    def _fill_fallbacks(self) -> "Settings":
        self.router_model = self.router_model or self.chat_model
        self.summary_model = self.summary_model or self.router_model
        self.judge_model = self.judge_model or self.chat_model
        self.embed_base_url = self.embed_base_url or self.llm_base_url
        if not self.allowed_origins:
            self.allowed_origins = [
                origin
                for host in self.allowed_hosts
                for origin in (f"http://{host}:5173", f"http://{host}")
            ]
        return self

    def with_overrides(self, **overrides: Any) -> "Settings":
        """A validated copy (durations and lists parse), unlike `model_copy`."""
        return type(self).model_validate({**self.model_dump(), **overrides})

    @property
    def sqlalchemy_url(self) -> str:
        """psycopg 3 URL, used for both the async engine and Alembic."""
        if self.database_url is not None:
            url = self.database_url.get_secret_value()
        else:
            password = self.db_password.get_secret_value() if self.db_password else ""
            auth = f"{self.postgres_user}:{password}" if password else self.postgres_user
            url = (
                f"postgresql://{auth}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
            )
        return re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg://", url)

    @property
    def psycopg_dsn(self) -> str:
        """Plain libpq URL for psycopg connections (LISTEN, the LangGraph checkpointer)."""
        return self.sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        yaml_settings = YamlConfigSettingsSource(settings_cls, yaml_file=config_file())
        return init_settings, env_settings, dotenv_settings, file_secret_settings, yaml_settings


@lru_cache
def get_settings() -> Settings:
    return Settings()
