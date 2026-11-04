"""Read-only chat (M2): who sent a queued message, answer flags, run heartbeats.

- `messages.client_id`: a queued message runs later, possibly in another process, as this client.
- `messages.meta`: answer flags (`citation_repaired`, `uncited`, `degraded`, ...).
- `runs.heartbeat_at`: a `running` run with no heartbeat for `run_stale_after` is marked failed.

LangGraph checkpoint tables are created by `notes-ai migrate` via `AsyncPostgresSaver.setup()`,
because the library owns (and versions) that DDL.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE messages ADD COLUMN client_id uuid REFERENCES clients (id) ON DELETE SET NULL"
    )
    op.execute("ALTER TABLE messages ADD COLUMN meta jsonb NOT NULL DEFAULT '{}'")
    op.execute("ALTER TABLE runs ADD COLUMN heartbeat_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS heartbeat_at")
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS meta")
    op.execute("ALTER TABLE messages DROP COLUMN IF EXISTS client_id")
