"""A tool run's log lines (P3-T7c1, SPEC §7.5 "stream logs", ADR-0102).

- ``results.tool_run_log``: the ``{"type": "log"}`` lines a run's tool printed, per attempt, in the order it printed
  them, at most the panel's ``engine_bay.log_lines`` per attempt. They are the tool's words: T-05 shows them as
  text, to the organisation's admins only (``tools:manage``).
- ``results.tool_run.logs_dropped``: the attempt's lines past that cap, counted, not kept.

The tool runner writes them as ``<tenant>_rw``, replacing an attempt's lines when the attempt starts again; the
data-api reads them as ``<tenant>_ro``. ``<tenant>_engine_ro`` reads nothing in ``results`` (ADR-0087).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-15
"""

from __future__ import annotations

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE results.tool_run_log (
            run_id    text NOT NULL REFERENCES results.tool_run (id),
            attempt   integer NOT NULL CONSTRAINT log_attempt CHECK (attempt >= 1),
            seq       integer NOT NULL CONSTRAINT log_seq CHECK (seq >= 0),
            level     text NOT NULL CONSTRAINT log_level CHECK (level IN ('debug', 'info', 'warning', 'error')),
            msg       text NOT NULL CONSTRAINT log_msg CHECK (length(msg) <= 500),
            logged_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, attempt, seq)
        )
        """
    )
    op.execute(
        "ALTER TABLE results.tool_run ADD COLUMN logs_dropped integer NOT NULL DEFAULT 0 "
        "CONSTRAINT tool_run_logs_dropped CHECK (logs_dropped >= 0)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE results.tool_run DROP COLUMN IF EXISTS logs_dropped")
    op.execute("DROP TABLE IF EXISTS results.tool_run_log")
