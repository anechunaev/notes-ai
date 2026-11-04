"""Writes, approvals, versions and trash (M3).

`note_versions` becomes the change log that undo works from: one row per applied change.
- `content` is the bytes before the change (for a create: the created bytes).
- `after_hash` is the hash the change produced; undo refuses (`conflict`) if the file moved on.
- `new_path` (move), `trash_item_id` (delete), `approval_id`, `session_id`.
- `undone_by` is the change_id of the undo that reversed it.
- reason `create` joins edit|delete|move|undo.

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE note_versions DROP CONSTRAINT note_versions_reason_check")
    op.execute(
        "ALTER TABLE note_versions ADD CONSTRAINT note_versions_reason_check "
        "CHECK (reason IN ('create', 'edit', 'delete', 'move', 'undo'))"
    )
    op.execute(
        """
        ALTER TABLE note_versions
            ADD COLUMN after_hash text,
            ADD COLUMN new_path text,
            ADD COLUMN trash_item_id uuid REFERENCES trash_items (id) ON DELETE SET NULL,
            ADD COLUMN approval_id uuid,
            ADD COLUMN session_id uuid,
            ADD COLUMN undone_by uuid
        """
    )
    op.execute("CREATE INDEX note_versions_created_at ON note_versions (created_at DESC)")
    op.execute("CREATE INDEX approvals_run ON approvals (run_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS approvals_run")
    op.execute("DROP INDEX IF EXISTS note_versions_created_at")
    op.execute(
        """
        ALTER TABLE note_versions
            DROP COLUMN IF EXISTS undone_by,
            DROP COLUMN IF EXISTS session_id,
            DROP COLUMN IF EXISTS approval_id,
            DROP COLUMN IF EXISTS trash_item_id,
            DROP COLUMN IF EXISTS new_path,
            DROP COLUMN IF EXISTS after_hash
        """
    )
    op.execute("DELETE FROM note_versions WHERE reason = 'create'")
    op.execute("ALTER TABLE note_versions DROP CONSTRAINT note_versions_reason_check")
    op.execute(
        "ALTER TABLE note_versions ADD CONSTRAINT note_versions_reason_check "
        "CHECK (reason IN ('edit', 'delete', 'move', 'undo'))"
    )
