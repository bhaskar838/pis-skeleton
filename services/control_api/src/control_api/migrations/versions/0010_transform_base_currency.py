"""Phase 2 (P2-T2b2, ADR-0058): the transform worker reads the organisation's base currency.

Plan D12 fills ``<x>_base_minor`` and ``fx_rate_to_base`` for amounts already in the organisation's base currency
(the business profile's currency), so ``dcs_control_transform`` (ADR-0047) also reads:

* ``org``         its key and the business profile, nothing else;
* ``membership``  only the three columns ``org``'s row policy looks at (its ``EXISTS`` runs as the reader).

It still writes nothing, and the org-scope policies still apply on top: one organisation at a time.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        GRANT SELECT (id, business_profile) ON org TO dcs_control_transform;
        GRANT SELECT (org_id, user_id, status) ON membership TO dcs_control_transform;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        REVOKE SELECT (org_id, user_id, status) ON membership FROM dcs_control_transform;
        REVOKE SELECT (id, business_profile) ON org FROM dcs_control_transform;
        """
    )
