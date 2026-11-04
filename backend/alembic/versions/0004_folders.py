"""Folders as projects (§2.4): a note's folder, index versioning and folder summaries.

- `notes.folder`: the immediate parent folder (`''` at the vault root), the unit notes are
  grouped by in retrieval and in the prompt.
- `notes.index_version`: bumped by the indexer when chunking changes (e.g. the folder joined
  the chunk prefix), so unchanged notes are re-chunked by the next reconcile scan.
- `folders`: one LLM summary per folder (`kind` project|collection), searchable by both
  branches. `inputs_hash` covers the members' paths and content hashes.
- `ingest_jobs.reason = 'folder'`: (re)summarize the folder named by `path`.

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-30
"""

from collections.abc import Sequence

from alembic import op

from notes_ai.core.config import get_settings

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE notes ADD COLUMN folder text "
        "GENERATED ALWAYS AS (regexp_replace(path, '/?[^/]*$', '')) STORED"
    )
    op.execute("CREATE INDEX notes_folder ON notes (folder) WHERE deleted_at IS NULL")
    op.execute("ALTER TABLE notes ADD COLUMN index_version integer NOT NULL DEFAULT 1")
    op.execute(
        f"""
        CREATE TABLE folders (
            path text PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN ('project', 'collection')),
            summary text NOT NULL,
            inputs_hash text NOT NULL,
            summary_model text NOT NULL,
            note_count integer NOT NULL,
            tsv tsvector GENERATED ALWAYS AS (
                to_tsvector('simple', f_unaccent(replace(path, '/', ' / ') || ' ' || summary))
            ) STORED,
            embedding vector({get_settings().embed_dim}),
            embedding_model text,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX folders_embedding_hnsw ON folders "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
    )
    op.execute("CREATE INDEX folders_tsv ON folders USING gin (tsv)")
    op.execute("ALTER TABLE ingest_jobs DROP CONSTRAINT ingest_jobs_reason_check")
    op.execute(
        "ALTER TABLE ingest_jobs ADD CONSTRAINT ingest_jobs_reason_check "
        "CHECK (reason IN ('event', 'reconcile', 'reembed', 'delete', 'folder'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM ingest_jobs WHERE reason = 'folder'")
    op.execute("ALTER TABLE ingest_jobs DROP CONSTRAINT ingest_jobs_reason_check")
    op.execute(
        "ALTER TABLE ingest_jobs ADD CONSTRAINT ingest_jobs_reason_check "
        "CHECK (reason IN ('event', 'reconcile', 'reembed', 'delete'))"
    )
    op.execute("DROP TABLE IF EXISTS folders")
    op.execute("ALTER TABLE notes DROP COLUMN IF EXISTS index_version")
    op.execute("DROP INDEX IF EXISTS notes_folder")
    op.execute("ALTER TABLE notes DROP COLUMN IF EXISTS folder")
