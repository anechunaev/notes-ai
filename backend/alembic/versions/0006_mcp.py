"""MCP and shared live sessions (M4).

- `approvals.run_id` is nullable: a gated write called directly over MCP (not via `ask_notes`)
  has no run. It is applied by whoever decides it, with the requester's grant.
- `sessions.kind`: `tools` is the one session per MCP client that holds those run-less approvals
  (and their events), so they show up in the web UI like any other session.

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE approvals ALTER COLUMN run_id DROP NOT NULL")
    op.execute(
        "ALTER TABLE sessions ADD COLUMN kind text NOT NULL DEFAULT 'chat' "
        "CHECK (kind IN ('chat', 'tools'))"
    )
    op.execute(
        "CREATE UNIQUE INDEX sessions_tools_per_client ON sessions (origin_client_id) "
        "WHERE kind = 'tools'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS sessions_tools_per_client")
    op.execute("ALTER TABLE sessions DROP COLUMN IF EXISTS kind")
    op.execute("DELETE FROM approvals WHERE run_id IS NULL")
    op.execute("ALTER TABLE approvals ALTER COLUMN run_id SET NOT NULL")
