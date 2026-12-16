"""Phase 3 (P3-T7d2, ADR-0104): the sandbox-minute quota's alerts (SPEC §15: "alert at 80%").

``sandbox_alert`` remembers which alert an organisation was sent for which calendar month (UTC): ``alert`` when its
runs reached 80% of the panel's monthly quota, ``spent`` when they reached all of it. The control worker inserts a
row before it notifies, and notifies only when the insert added one, so each alert goes out once a month. RLS scopes
rows to the organisation.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-15
"""

from __future__ import annotations

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE sandbox_alert (
            org_id      uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            month       date NOT NULL CHECK (extract(day FROM month) = 1),
            level       text NOT NULL CHECK (level IN ('alert', 'spent')),
            minutes     numeric(12, 1) NOT NULL CHECK (minutes >= 0),
            quota       integer NOT NULL CHECK (quota >= 0),
            sent_at     timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, month, level)
        );

        ALTER TABLE sandbox_alert ENABLE ROW LEVEL SECURITY;
        ALTER TABLE sandbox_alert FORCE ROW LEVEL SECURITY;
        CREATE POLICY sandbox_alert_scope ON sandbox_alert
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT, INSERT ON sandbox_alert TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS sandbox_alert;")
