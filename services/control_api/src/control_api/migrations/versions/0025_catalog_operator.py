"""Phase 4 (P4-T2b, ADR-0132): the operator's own values on the connector catalog (M-04).

* ``connector_catalog``  three columns the deploy's load never writes, beside ``enabled``: ``operator_aliases`` (names
  staff add, as a search compares them: a candidate merged as an alias), ``operator_notes`` (staff's own words) and
  ``rate_per_second`` (a lower rate for every source of the entry's connector than its spec's, ADR-0126 §1), with
  ``operator_updated_at``. The app role may update them and ``enabled``, in platform scope (the update policy); the
  acquire worker's login reads the override (and the ID it is keyed by), nothing else of the catalog.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-22
"""

from __future__ import annotations

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE connector_catalog
            ADD COLUMN operator_aliases text[] NOT NULL DEFAULT '{}'
                CHECK (cardinality(operator_aliases) <= 20),
            ADD COLUMN operator_notes text CHECK (length(operator_notes) BETWEEN 1 AND 2000),
            ADD COLUMN rate_per_second numeric CHECK (rate_per_second > 0 AND rate_per_second <= 1000),
            ADD COLUMN operator_updated_at timestamptz;
        GRANT UPDATE (operator_aliases, operator_notes, rate_per_second, operator_updated_at)
            ON connector_catalog TO dcs_control_app;
        GRANT SELECT (id, rate_per_second) ON connector_catalog TO dcs_control_acquire;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        REVOKE SELECT (id, rate_per_second) ON connector_catalog FROM dcs_control_acquire;
        ALTER TABLE connector_catalog
            DROP COLUMN IF EXISTS operator_updated_at,
            DROP COLUMN IF EXISTS rate_per_second,
            DROP COLUMN IF EXISTS operator_notes,
            DROP COLUMN IF EXISTS operator_aliases;
        """
    )
