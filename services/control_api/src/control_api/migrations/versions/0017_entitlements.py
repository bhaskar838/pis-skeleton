"""Phase 3 (P3-T6b, ADR-0094): entitlements and sandbox minutes (SPEC §7.4, §15).

* The tool runner checks every run against the organisation's toolkit (``Entitlements.can_run``): its login
  ``dcs_control_tools`` reads ``tool_activation``, one organisation at a time (the table's RLS).
* ``sandbox_usage`` is one row per attempt that ran in a sandbox: the seconds it used, by tool and version. The
  tool runner adds rows and never changes one; control-api reads them, summed per organisation and month. RLS scopes
  them to the organisation. The quota that reads them is P3-T7d's.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-15
"""

from __future__ import annotations

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        GRANT SELECT ON tool_activation TO dcs_control_tools;

        CREATE TABLE sandbox_usage (
            org_id        uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            run_id        text NOT NULL CHECK (run_id ~ '^run_[0-9a-f]{{32}}$'),
            attempt       integer NOT NULL CHECK (attempt BETWEEN 1 AND 100),
            tool_id       text NOT NULL CHECK (length(tool_id) BETWEEN 1 AND 131),
            tool_version  text NOT NULL CHECK (length(tool_version) BETWEEN 5 AND 32),
            seconds       numeric(10, 3) NOT NULL CHECK (seconds >= 0),
            ended_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, run_id, attempt)
        );
        CREATE INDEX sandbox_usage_by_month ON sandbox_usage (org_id, ended_at);

        ALTER TABLE sandbox_usage ENABLE ROW LEVEL SECURITY;
        ALTER TABLE sandbox_usage FORCE ROW LEVEL SECURITY;
        CREATE POLICY sandbox_usage_scope ON sandbox_usage
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT ON sandbox_usage TO dcs_control_app;
        GRANT SELECT, INSERT ON sandbox_usage TO dcs_control_tools;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS sandbox_usage;
        REVOKE SELECT ON tool_activation FROM dcs_control_tools;
        """
    )
