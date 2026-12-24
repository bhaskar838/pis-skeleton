"""Phase 5 (P5-T2a, ADR-0154): what a database source holds.

``source_discovery``: the last time DCS looked into a database source, one row per source. ``ciphertext`` is the list of
its tables, columns and keys (``dcs_connector_sdk.sql.catalog``), sealed with the tenant's key for
``dcs:v1:<tenant>:source_discovery:<source>``: names only, but a table's name can say what a business does. ``reason``
is why the last look failed (a connector's reason code), with what was found before kept beside it. Forced RLS scopes
rows to the organisation; the acquire worker writes them and control-api reads them to list the tables and to check
what the owner chose.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-24
"""

from __future__ import annotations

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE source_discovery (
            source_id   uuid PRIMARY KEY REFERENCES source(id) ON DELETE CASCADE,
            org_id      uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            looked_at   timestamptz NOT NULL,
            reason      text CHECK (reason ~ '^[a-z][a-z_]{{1,40}}$'),
            found_at    timestamptz,
            tables      integer NOT NULL DEFAULT 0 CHECK (tables >= 0),
            left_out    integer NOT NULL DEFAULT 0 CHECK (left_out >= 0),
            ciphertext  bytea,
            nonce       bytea,
            aad         text,
            CHECK (num_nonnulls(found_at, ciphertext, nonce, aad) IN (0, 4)),
            CHECK (found_at IS NOT NULL OR reason IS NOT NULL)
        );
        CREATE INDEX source_discovery_org_idx ON source_discovery (org_id);
        ALTER TABLE source_discovery ENABLE ROW LEVEL SECURITY;
        ALTER TABLE source_discovery FORCE ROW LEVEL SECURITY;
        CREATE POLICY source_discovery_scope ON source_discovery
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});
        GRANT SELECT, DELETE ON source_discovery TO dcs_control_app;
        GRANT SELECT, INSERT, UPDATE ON source_discovery TO dcs_control_acquire;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS source_discovery")
