"""Data Readiness Profile snapshots (P2-T12, SPEC §6.11, ADR-0070).

``drp.snapshot`` keeps each DRP v1 document (``contracts/drp.v1.json``) the transform worker writes after a load or a
replay, when it says something the latest did not (``content_hash`` leaves out the clock). The data-api reads the
latest as ``<tenant>_ro``. The worker role adds snapshots and never changes or deletes one: the history is what the
Assignment Engine's re-assessments (P3) compare.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE drp.snapshot (
            id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            generated_at timestamptz NOT NULL,
            drp_version  text NOT NULL,
            tps_version  text NOT NULL,
            cbm_version  text NOT NULL,
            content_hash text NOT NULL CONSTRAINT snapshot_content_hash CHECK (content_hash ~ '^sha256:[0-9a-f]{64}$'),
            drp          jsonb NOT NULL CONSTRAINT snapshot_drp_object CHECK (jsonb_typeof(drp) = 'object')
        )
        """
    )
    op.execute("CREATE INDEX snapshot_latest ON drp.snapshot (generated_at DESC)")
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON drp.snapshot FROM %I', current_database() || '_rw');
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS drp.snapshot")
