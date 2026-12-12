"""Phase 3 (P3-T7b2, ADR-0088): what the tool runner may read in the Control DB.

``dcs_control_tools`` (created by ``control_api.bootstrap``, like the other roles) is the tool runner's login. It
keeps runs and their results in tenant databases as ``<tenant>_rw``, so it reads:

* ``tenant_key``       to unwrap the tenant's data key, which opens the sealed password;
* ``credential``       only rows of kind ``tenant_db_role:rw`` (a restrictive policy, as for the other workers);
* ``platform_setting`` panel values (``engine_bay.*``); sealed platform secrets stay out of reach;
* ``tool``, ``tool_version`` the registry: a version's image, digest, manifest and status (platform tables every
  scope reads, ADR-0085);
* ``org``              the country and the business profile (the run's locale); only those columns and the keys;
* ``membership``       only the three columns ``org``'s row policy looks at (its ``EXISTS`` runs as the reader).

It writes nothing. The tables' existing org-scope policies still apply on top.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        GRANT USAGE ON SCHEMA public TO dcs_control_tools;
        GRANT SELECT ON tenant_key, credential, platform_setting, tool, tool_version TO dcs_control_tools;
        GRANT SELECT (id, tenant_id, country, business_profile) ON org TO dcs_control_tools;
        GRANT SELECT (org_id, user_id, status) ON membership TO dcs_control_tools;
        CREATE POLICY credential_tools_rw_only ON credential AS RESTRICTIVE FOR SELECT TO dcs_control_tools
            USING (kind = 'tenant_db_role:rw');
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS credential_tools_rw_only ON credential;
        REVOKE SELECT (org_id, user_id, status) ON membership FROM dcs_control_tools;
        REVOKE SELECT (id, tenant_id, country, business_profile) ON org FROM dcs_control_tools;
        REVOKE SELECT ON tenant_key, credential, platform_setting, tool, tool_version FROM dcs_control_tools;
        REVOKE USAGE ON SCHEMA public FROM dcs_control_tools;
        """
    )
