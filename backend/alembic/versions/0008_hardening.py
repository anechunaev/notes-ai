"""Hardening (M6).

- `runs.status` gains `interrupted` (a run stopped by a shutdown, resumable from its checkpoint)
  and `runs.resumes` counts resumes (one is allowed; a second interruption fails the run).
- `note_versions.args_hash`: a resumed run doesn't apply the same write twice (§2.7).
- Indexes for the retention jobs (`session_events.created_at`, `steps.started_at`).
- `notes_ai_app`, the role the services connect as (§2.11): DML on every table except
  `audit_log`, which is SELECT + INSERT only. No TRUNCATE, no DDL. `notes-ai migrate` gives it
  LOGIN and the password from the `app_db_password` secret. Default privileges cover tables
  created later by the owner (LangGraph's checkpoint tables, later migrations).
- Re-embedding (§4.2) needs DDL on a column whose dimension is only known at runtime. The app
  role can't run DDL, so the three steps are SECURITY DEFINER functions owned by the schema
  owner: `reembed_begin(dim)` adds the shadow columns, `reembed_swap()` swaps them in and
  rebuilds the HNSW indexes, `reembed_abort()` drops them.

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "notes_ai_app"
HNSW = "USING hnsw ({col} vector_cosine_ops) WITH (m = 16, ef_construction = 64)"


def upgrade() -> None:
    op.execute("ALTER TABLE runs DROP CONSTRAINT runs_status_check")
    op.execute(
        "ALTER TABLE runs ADD CONSTRAINT runs_status_check CHECK (status IN ("
        "'running', 'waiting_approval', 'interrupted', 'completed', 'failed', 'cancelled'))"
    )
    op.execute("ALTER TABLE runs ADD COLUMN resumes integer NOT NULL DEFAULT 0")
    op.execute("DROP INDEX runs_status")
    op.execute(
        "CREATE INDEX runs_status ON runs (status) "
        "WHERE status IN ('running', 'waiting_approval', 'interrupted')"
    )
    op.execute("ALTER TABLE note_versions ADD COLUMN args_hash text")
    op.execute(
        "CREATE INDEX note_versions_run_args ON note_versions (run_id, args_hash) "
        "WHERE run_id IS NOT NULL"
    )
    op.execute("CREATE INDEX session_events_created_at ON session_events (created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS steps_started_at ON steps (started_at)")

    _app_role()
    _reembed_functions()


def _app_role() -> None:
    op.execute(
        f"""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                CREATE ROLE {APP_ROLE} NOLOGIN;
            END IF;
        END $$
        """
    )
    op.execute(f"GRANT CONNECT ON DATABASE {_db()} TO {APP_ROLE}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP_ROLE}")
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}")
    op.execute(f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {APP_ROLE}")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP_ROLE}"
    )
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {APP_ROLE}"
    )
    # Append-only for the app: the trigger blocks UPDATE/DELETE/TRUNCATE for everyone, and the
    # missing privileges mean the app couldn't even drop the trigger.
    op.execute(f"REVOKE UPDATE, DELETE ON audit_log FROM {APP_ROLE}")
    op.execute(f"REVOKE ALL ON alembic_version FROM {APP_ROLE}")
    op.execute(f"GRANT SELECT ON alembic_version TO {APP_ROLE}")


def _reembed_functions() -> None:
    op.execute(
        """
        CREATE FUNCTION reembed_begin(dim integer) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
        BEGIN
            IF dim < 1 OR dim > 16000 THEN
                RAISE EXCEPTION 'bad embedding dimension %', dim;
            END IF;
            ALTER TABLE chunks DROP COLUMN IF EXISTS embedding_next,
                               DROP COLUMN IF EXISTS embedding_next_model;
            ALTER TABLE folders DROP COLUMN IF EXISTS embedding_next,
                                DROP COLUMN IF EXISTS embedding_next_model;
            EXECUTE format('ALTER TABLE chunks ADD COLUMN embedding_next vector(%s), '
                           'ADD COLUMN embedding_next_model text', dim);
            EXECUTE format('ALTER TABLE folders ADD COLUMN embedding_next vector(%s), '
                           'ADD COLUMN embedding_next_model text', dim);
        END $$
        """
    )
    op.execute(
        f"""
        CREATE FUNCTION reembed_swap() RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
        BEGIN
            DROP INDEX IF EXISTS chunks_embedding_hnsw;
            DROP INDEX IF EXISTS folders_embedding_hnsw;
            ALTER TABLE chunks DROP COLUMN embedding, DROP COLUMN embedding_model;
            ALTER TABLE chunks RENAME COLUMN embedding_next TO embedding;
            ALTER TABLE chunks RENAME COLUMN embedding_next_model TO embedding_model;
            ALTER TABLE folders DROP COLUMN embedding, DROP COLUMN embedding_model;
            ALTER TABLE folders RENAME COLUMN embedding_next TO embedding;
            ALTER TABLE folders RENAME COLUMN embedding_next_model TO embedding_model;
            CREATE INDEX chunks_embedding_hnsw ON chunks {HNSW.format(col="embedding")};
            CREATE INDEX folders_embedding_hnsw ON folders {HNSW.format(col="embedding")};
        END $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION reembed_abort() RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
        BEGIN
            ALTER TABLE chunks DROP COLUMN IF EXISTS embedding_next,
                               DROP COLUMN IF EXISTS embedding_next_model;
            ALTER TABLE folders DROP COLUMN IF EXISTS embedding_next,
                                DROP COLUMN IF EXISTS embedding_next_model;
        END $$
        """
    )
    for fn in ("reembed_begin(integer)", "reembed_swap()", "reembed_abort()"):
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO {APP_ROLE}")


def _db() -> str:
    name = op.get_bind().exec_driver_sql("SELECT current_database()").scalar_one()
    return '"' + name.replace('"', '""') + '"'


def downgrade() -> None:
    for fn in ("reembed_begin(integer)", "reembed_swap()", "reembed_abort()"):
        op.execute(f"DROP FUNCTION IF EXISTS {fn}")
    op.execute(
        f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                ALTER DEFAULT PRIVILEGES IN SCHEMA public
                    REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {APP_ROLE};
                ALTER DEFAULT PRIVILEGES IN SCHEMA public
                    REVOKE USAGE, SELECT ON SEQUENCES FROM {APP_ROLE};
                DROP OWNED BY {APP_ROLE};
            END IF;
        END $$
        """
    )
    # The role itself is cluster-wide (other databases may use it): it stays, without privileges.
    op.execute("DROP INDEX IF EXISTS steps_started_at")
    op.execute("DROP INDEX IF EXISTS session_events_created_at")
    op.execute("DROP INDEX IF EXISTS note_versions_run_args")
    op.execute("ALTER TABLE note_versions DROP COLUMN args_hash")
    op.execute("DROP INDEX runs_status")
    op.execute(
        "CREATE INDEX runs_status ON runs (status) WHERE status IN ('running', 'waiting_approval')"
    )
    op.execute("ALTER TABLE runs DROP COLUMN resumes")
    op.execute("UPDATE runs SET status = 'failed', error_code = 'interrupted' "
               "WHERE status = 'interrupted'")  # fmt: skip
    op.execute("ALTER TABLE runs DROP CONSTRAINT runs_status_check")
    op.execute(
        "ALTER TABLE runs ADD CONSTRAINT runs_status_check CHECK (status IN ("
        "'running', 'waiting_approval', 'completed', 'failed', 'cancelled'))"
    )
