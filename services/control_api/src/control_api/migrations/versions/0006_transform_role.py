"""Phase 2 (P2-T9b2, ADR-0047): what the transform worker may read in the Control DB.

``dcs_control_transform`` (created by ``control_api.bootstrap``, like the other roles) is the transform worker's login.
The worker loads datasets into tenant databases as ``<tenant>_rw``, so it reads:

* ``tenant_key``       to unwrap the tenant's data key, which opens the sealed password;
* ``credential``       only rows of kind ``tenant_db_role:rw`` (a restrictive policy, as for the data-api reader);
* ``platform_setting`` panel values (``fuel_lines.transform_*``); sealed platform secrets stay out of reach.

It writes nothing. The tables' existing org-scope policies still apply on top.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        GRANT USAGE ON SCHEMA public TO dcs_control_transform;
        GRANT SELECT ON tenant_key, credential, platform_setting TO dcs_control_transform;
        CREATE POLICY credential_transform_rw_only ON credential AS RESTRICTIVE FOR SELECT TO dcs_control_transform
            USING (kind = 'tenant_db_role:rw');
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS credential_transform_rw_only ON credential;
        REVOKE SELECT ON tenant_key, credential, platform_setting FROM dcs_control_transform;
        REVOKE USAGE ON SCHEMA public FROM dcs_control_transform;
        """
    )
