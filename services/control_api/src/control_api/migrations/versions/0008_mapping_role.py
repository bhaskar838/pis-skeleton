"""Phase 2 (P2-T6a2, ADR-0050): what the mapping worker may read and write in the Control DB.

``dcs_control_mapping`` (created by ``control_api.bootstrap``, like the other roles) is the mapping worker's login.
It writes Mapping Spec versions into tenant databases as ``<tenant>_rw`` and asks the Model Gateway, so it reads:

* ``tenant_key``       to unwrap the tenant's data key, which opens the sealed password;
* ``credential``       only rows of kind ``tenant_db_role:rw`` (a restrictive policy, as for the transform worker);
* ``platform_setting`` panel values (``fuel_lines.*``); sealed platform secrets stay out of reach;
* ``org``              the region (the model's route), the country and the business profile's currency (the
  locale); only those columns and the keys;
* ``membership``       only the three columns ``org``'s row policy looks at (its ``EXISTS`` runs as the reader);
* ``consent_record``   the organisation's ``llm_processing`` choice (the gateway's policy);

and it meters every model call: ``llm_call``, read and insert (``INSERT ... RETURNING`` needs the read), never
update or delete. The tables' org-scope policies still apply on top: one organisation at a time.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        GRANT USAGE ON SCHEMA public TO dcs_control_mapping;
        GRANT SELECT ON tenant_key, credential, platform_setting, consent_record TO dcs_control_mapping;
        GRANT SELECT (id, tenant_id, country, region, business_profile) ON org TO dcs_control_mapping;
        GRANT SELECT (org_id, user_id, status) ON membership TO dcs_control_mapping;
        GRANT SELECT, INSERT ON llm_call TO dcs_control_mapping;
        CREATE POLICY credential_mapping_rw_only ON credential AS RESTRICTIVE FOR SELECT TO dcs_control_mapping
            USING (kind = 'tenant_db_role:rw');
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS credential_mapping_rw_only ON credential;
        REVOKE SELECT, INSERT ON llm_call FROM dcs_control_mapping;
        REVOKE SELECT (org_id, user_id, status) ON membership FROM dcs_control_mapping;
        REVOKE SELECT (id, tenant_id, country, region, business_profile) ON org FROM dcs_control_mapping;
        REVOKE SELECT ON tenant_key, credential, platform_setting, consent_record FROM dcs_control_mapping;
        REVOKE USAGE ON SCHEMA public FROM dcs_control_mapping;
        """
    )
