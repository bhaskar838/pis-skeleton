"""Phase 4 (P4-T4b, ADR-0117): API syncs — connector versions, sync state and the acquire worker's login.

* ``connector_version``  each connector version a release ships (SPEC §11.1): its Connector Spec v1 and the spec's
  SHA-256. A platform table every scope reads, like the tool registry: forced RLS, inserts in platform scope only. The
  acquire worker inserts its connectors when it starts and never updates one: a released version never changes (a
  changed spec is a new version).
* ``sync_state``         each stream's cursor (SPEC §5.4): ``dcs_connector_sdk.state.StreamState`` as JSON, the cursor
  and hashed boundary keys, never a record's value. Moved on only once the batch that read up to it is committed.
  RLS scopes rows to the organisation.
* ``source.status`` gains ``needs_reauth`` (a refused token, P4-T5c) and ``sync_run.trigger`` gains ``webhook``
  (P4-T6c); one credential per source and kind.

``dcs_control_acquire`` (created by ``control_api.bootstrap``) is the acquire worker's login. It reads, one
organisation at a time unless a system workflow sets platform scope:

* ``source``           the columns a sync needs, and updates only its status and when it last synced;
* ``sync_run``         reads its runs and updates their progress (control-api makes them);
* ``sync_state``       reads and writes cursors;
* ``credential``       only its sources' kinds (``source_auth``, ``oauth_token``, with a source), read and written
  (a restrictive policy for each command: P4-T5a's write path seals them here);
* ``tenant_key``       to open and seal those credentials;
* ``consent_record``   the consent in force when a sync began (the manifest's ``consent_record_id``);
* ``org``, ``membership`` the org's ID, tenant and status, and the three columns ``org``'s row policy reads;
* ``platform_setting`` panel values; ``connector_version`` reads and inserts.

It never deletes and opens no tenant database: the registry (queue ``registry``) commits its batches.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
SOURCE_KINDS = "kind IN ('source_auth', 'oauth_token') AND source_id IS NOT NULL"
TRIGGERS = "'upload','email','sftp','schedule','manual','concierge'"


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE source DROP CONSTRAINT source_status_check;
        ALTER TABLE source ADD CONSTRAINT source_status_check
            CHECK (status IN ('active','paused','error','needs_reauth','deleted'));
        ALTER TABLE sync_run DROP CONSTRAINT sync_run_trigger_check;
        ALTER TABLE sync_run ADD CONSTRAINT sync_run_trigger_check CHECK (trigger IN ({TRIGGERS},'webhook'));
        CREATE UNIQUE INDEX credential_source_kind_uq ON credential (source_id, kind) WHERE source_id IS NOT NULL;

        CREATE TABLE connector_version (
            connector_id  text NOT NULL CHECK (connector_id ~ '^[a-z][a-z0-9_]{{1,62}}$'),
            version       text NOT NULL CHECK (version ~ '^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)$'),
            spec          jsonb NOT NULL,
            spec_sha256   text NOT NULL CHECK (spec_sha256 ~ '^[0-9a-f]{{64}}$'),
            image_digest  text CHECK (image_digest ~ '^sha256:[0-9a-f]{{64}}$'),
            status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active','retired')),
            released_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (connector_id, version)
        );
        ALTER TABLE connector_version ENABLE ROW LEVEL SECURITY;
        ALTER TABLE connector_version FORCE ROW LEVEL SECURITY;
        CREATE POLICY connector_version_read ON connector_version FOR SELECT USING (true);
        CREATE POLICY connector_version_insert ON connector_version FOR INSERT WITH CHECK ({PLATFORM});

        CREATE TABLE sync_state (
            source_id          uuid NOT NULL REFERENCES source(id) ON DELETE CASCADE,
            stream             text NOT NULL CHECK (stream ~ '^[a-z0-9]+([_-][a-z0-9]+)*$' AND length(stream) <= 64),
            org_id             uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            cursor             jsonb NOT NULL CHECK (jsonb_typeof(cursor) = 'object'),
            connector_version  text NOT NULL,
            batch_id           uuid NOT NULL,
            sync_run_id        uuid REFERENCES sync_run(id) ON DELETE SET NULL,
            updated_at         timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (source_id, stream)
        );
        CREATE INDEX sync_state_org_idx ON sync_state (org_id);
        ALTER TABLE sync_state ENABLE ROW LEVEL SECURITY;
        ALTER TABLE sync_state FORCE ROW LEVEL SECURITY;
        CREATE POLICY sync_state_scope ON sync_state
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT ON connector_version TO dcs_control_app, dcs_control_reader;
        GRANT SELECT, INSERT, UPDATE, DELETE ON sync_state TO dcs_control_app;

        GRANT USAGE ON SCHEMA public TO dcs_control_acquire;
        GRANT SELECT ON tenant_key, platform_setting, consent_record, sync_run, sync_state, connector_version
            TO dcs_control_acquire;
        GRANT INSERT ON connector_version TO dcs_control_acquire;
        GRANT INSERT, UPDATE ON sync_state TO dcs_control_acquire;
        GRANT UPDATE (workflow_id, status, started_at, finished_at, stats, error) ON sync_run TO dcs_control_acquire;
        GRANT SELECT (id, org_id, catalog_id, channel, config, status, last_sync_at) ON source TO dcs_control_acquire;
        GRANT UPDATE (status, last_sync_at, updated_at) ON source TO dcs_control_acquire;
        GRANT SELECT (id, tenant_id, status) ON org TO dcs_control_acquire;
        GRANT SELECT (org_id, user_id, status) ON membership TO dcs_control_acquire;
        GRANT SELECT, INSERT, UPDATE ON credential TO dcs_control_acquire;
        CREATE POLICY credential_acquire_read ON credential AS RESTRICTIVE FOR SELECT TO dcs_control_acquire
            USING ({SOURCE_KINDS});
        CREATE POLICY credential_acquire_insert ON credential AS RESTRICTIVE FOR INSERT TO dcs_control_acquire
            WITH CHECK ({SOURCE_KINDS});
        CREATE POLICY credential_acquire_update ON credential AS RESTRICTIVE FOR UPDATE TO dcs_control_acquire
            USING ({SOURCE_KINDS}) WITH CHECK ({SOURCE_KINDS});
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        SELECT set_config('app.scope', 'platform', true);  -- the tables' forced RLS applies to their owner too
        DROP POLICY IF EXISTS credential_acquire_update ON credential;
        DROP POLICY IF EXISTS credential_acquire_insert ON credential;
        DROP POLICY IF EXISTS credential_acquire_read ON credential;
        REVOKE ALL ON credential, membership, org, source, sync_run, sync_state, connector_version, consent_record,
            platform_setting, tenant_key FROM dcs_control_acquire;
        REVOKE USAGE ON SCHEMA public FROM dcs_control_acquire;
        DROP TABLE IF EXISTS sync_state;
        DROP TABLE IF EXISTS connector_version;
        DROP INDEX IF EXISTS credential_source_kind_uq;
        UPDATE sync_run SET trigger = 'manual' WHERE trigger = 'webhook';
        ALTER TABLE sync_run DROP CONSTRAINT sync_run_trigger_check;
        ALTER TABLE sync_run ADD CONSTRAINT sync_run_trigger_check CHECK (trigger IN ({TRIGGERS}));
        UPDATE source SET status = 'error' WHERE status = 'needs_reauth';
        ALTER TABLE source DROP CONSTRAINT source_status_check;
        ALTER TABLE source ADD CONSTRAINT source_status_check
            CHECK (status IN ('active','paused','error','deleted'));
        """
    )
