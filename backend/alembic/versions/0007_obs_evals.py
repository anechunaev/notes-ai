"""Observability and evals (M5).

- `steps.ttft_ms`, `steps.gpu_seconds`, `runs.gpu_seconds`: per-step TTFT for streamed LLM calls,
  and GPU time from Ollama's `eval_duration + prompt_eval_duration` (local models cost $0).
- `feedback`: one rating per message; a later rating replaces the earlier one.
- `eval_cases`, `eval_runs`, `eval_results`: the eval runner's records (§3.2). One `eval_runs`
  row can be the baseline that later runs are compared to.

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE steps ADD COLUMN ttft_ms integer, ADD COLUMN gpu_seconds numeric(10,3)")
    op.execute("ALTER TABLE runs ADD COLUMN gpu_seconds numeric(10,3)")
    op.execute(
        "DELETE FROM feedback f USING feedback g "
        "WHERE f.message_id = g.message_id AND f.created_at < g.created_at"
    )
    op.execute("ALTER TABLE feedback ADD CONSTRAINT feedback_message_unique UNIQUE (message_id)")
    op.execute(
        """
        CREATE TABLE eval_cases (
            id text PRIMARY KEY,
            suite text NOT NULL,
            scenario text NOT NULL,
            spec jsonb NOT NULL,
            spec_hash text NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE eval_runs (
            id uuid PRIMARY KEY,
            started_at timestamptz NOT NULL DEFAULT now(),
            ended_at timestamptz,
            status text NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'completed', 'failed')),
            git_sha text,
            dirty boolean,
            prompt_version text,
            judge_prompt_version text,
            models jsonb NOT NULL DEFAULT '{}',
            config_hash text,
            suites text[] NOT NULL DEFAULT '{}',
            overrides jsonb NOT NULL DEFAULT '{}',
            summary jsonb,
            gates jsonb,
            passed boolean,
            baseline boolean NOT NULL DEFAULT false,
            baseline_run_id uuid REFERENCES eval_runs (id) ON DELETE SET NULL
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX eval_runs_one_baseline ON eval_runs (baseline) WHERE baseline")
    op.execute(
        """
        CREATE TABLE eval_results (
            id uuid PRIMARY KEY,
            eval_run_id uuid NOT NULL REFERENCES eval_runs (id) ON DELETE CASCADE,
            case_id text NOT NULL,
            metric text NOT NULL,
            value double precision,
            passed boolean,
            details jsonb,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX eval_results_run_metric ON eval_results (eval_run_id, metric)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS eval_results")
    op.execute("DROP TABLE IF EXISTS eval_runs")
    op.execute("DROP TABLE IF EXISTS eval_cases")
    op.execute("ALTER TABLE feedback DROP CONSTRAINT IF EXISTS feedback_message_unique")
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS gpu_seconds")
    op.execute("ALTER TABLE steps DROP COLUMN IF EXISTS ttft_ms, DROP COLUMN IF EXISTS gpu_seconds")
