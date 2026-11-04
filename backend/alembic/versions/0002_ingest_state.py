"""Ingest support: one queued job per path, and a small key/value table for service state.

`service_state` lets `ingest` publish facts the other services report in /health, e.g. the time
of the last reconcile scan and whether deletes are held by the mass-delete guard (§4.2).

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX ingest_jobs_one_queued ON ingest_jobs (path) WHERE status = 'queued'"
    )
    op.execute(
        """
        CREATE TABLE service_state (
            key text PRIMARY KEY,
            value jsonb NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS service_state")
    op.execute("DROP INDEX IF EXISTS ingest_jobs_one_queued")
