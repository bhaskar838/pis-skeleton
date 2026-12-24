"""Phase 5 (P5-T3b, ADR-0158): the Bridge's agents and pairing codes, and the relay's login.

* ``bridge_agent``        an agent paired with an organisation (SPEC §11.1): its machine, the certificate it signs in with
  (its SHA-256; ``renewed_*`` is the next one, until the agent first uses it), when it was last heard, and what its
  owner lets DCS read there (``resources``: IDs, adapters and the labels the owner typed; no address, path or
  secret, ADR-0157). ``connection_id`` names the one connection that serves it.
* ``bridge_pairing``      a pairing code: an HMAC of it (never the code), whose it is, until when, and the agent it made.
  Used once.
* ``bridge_pairing_try``  how many codes an address has tried this hour, over every relay replica: an HMAC of the
  address, never the address. Platform rows.
* ``bridge_event``        what the relay did that an organisation's audit log must say. The relay cannot write the
  hash chain, so it leaves a row here in the transaction that did it, and the control worker's sweep moves it there.
* ``bridge_org``          a view: the four things the relay knows about an organisation (its tenant, name, status and
  time zone). It is the owner's, so the relay needs no right on ``org``; ``org``'s row policy still applies.

``dcs_control_bridge`` (created by ``control_api.bootstrap``) is the relay's login. One organisation at a time, but
for the pairing code it looks up, it reads and writes these tables, column by column: **it can neither revoke an agent
nor undo a revocation**, make a code, or read any other table but the panel's values.

A change of an agent's status or connection is told to every relay replica at once (``NOTIFY dcs_bridge``, the agent's
ID only), so a revoked agent's stream closes without waiting for its next heartbeat.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-24
"""

from __future__ import annotations

from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
VERSION = r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(-[0-9A-Za-z.]{1,32})?$"


def _rls(table: str, using: str) -> str:
    return f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY {table}_scope ON {table} USING ({using}) WITH CHECK ({using});
    """


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE bridge_agent (
            id                   uuid PRIMARY KEY,
            org_id               uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            hostname             text NOT NULL CHECK (length(hostname) BETWEEN 1 AND 253),
            os                   text NOT NULL CHECK (os IN ('windows','linux')),
            architecture         text NOT NULL CHECK (architecture IN ('amd64','arm64')),
            os_version           text NOT NULL DEFAULT '' CHECK (length(os_version) <= 100),
            version              text NOT NULL CHECK (version ~ '{VERSION}'),
            status               text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
            cert_fingerprint     bytea NOT NULL CHECK (octet_length(cert_fingerprint) = 32),
            cert_not_after       timestamptz NOT NULL,
            renewed_fingerprint  bytea CHECK (octet_length(renewed_fingerprint) = 32),
            renewed_not_after    timestamptz,
            paired_by            uuid REFERENCES app_user(id) ON DELETE SET NULL,
            paired_at            timestamptz NOT NULL DEFAULT now(),
            connection_id        uuid,
            connected_at         timestamptz,
            last_seen_at         timestamptz NOT NULL DEFAULT now(),
            paused               boolean NOT NULL DEFAULT false,
            running_jobs         integer NOT NULL DEFAULT 0 CHECK (running_jobs >= 0),
            spool_bytes          bigint NOT NULL DEFAULT 0 CHECK (spool_bytes >= 0),
            resources            jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(resources) = 'array'),
            offline_notified_at  timestamptz,
            revoked_at           timestamptz,
            revoked_by           uuid REFERENCES app_user(id) ON DELETE SET NULL,
            CHECK (num_nonnulls(renewed_fingerprint, renewed_not_after) IN (0, 2)),
            CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
        );
        CREATE INDEX bridge_agent_org_idx ON bridge_agent (org_id, paired_at);
        CREATE INDEX bridge_agent_seen_idx ON bridge_agent (last_seen_at) WHERE status = 'active';
        {_rls("bridge_agent", f"{PLATFORM} OR org_id = {ORG}")}

        CREATE TABLE bridge_pairing (
            id          uuid PRIMARY KEY,
            org_id      uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            created_by  uuid NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
            code_hmac   bytea NOT NULL UNIQUE CHECK (octet_length(code_hmac) = 32),
            created_at  timestamptz NOT NULL DEFAULT now(),
            expires_at  timestamptz NOT NULL,
            used_at     timestamptz,
            agent_id    uuid REFERENCES bridge_agent(id) ON DELETE CASCADE,
            CHECK (num_nonnulls(used_at, agent_id) IN (0, 2))
        );
        CREATE INDEX bridge_pairing_org_idx ON bridge_pairing (org_id, expires_at);
        CREATE INDEX bridge_pairing_expires_idx ON bridge_pairing (expires_at);
        {_rls("bridge_pairing", f"{PLATFORM} OR org_id = {ORG}")}

        CREATE TABLE bridge_pairing_try (
            address_hmac  bytea NOT NULL CHECK (octet_length(address_hmac) = 32),
            hour          timestamptz NOT NULL,
            tries         integer NOT NULL CHECK (tries >= 0),
            PRIMARY KEY (address_hmac, hour)
        );
        {_rls("bridge_pairing_try", PLATFORM)}

        CREATE TABLE bridge_event (
            id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            org_id    uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            agent_id  uuid NOT NULL REFERENCES bridge_agent(id) ON DELETE CASCADE,
            kind      text NOT NULL CHECK (kind IN ('paired','certificate_renewed')),
            at        timestamptz NOT NULL DEFAULT now(),
            ip        inet,
            details   jsonb NOT NULL DEFAULT '{{}}' CHECK (jsonb_typeof(details) = 'object')
        );
        {_rls("bridge_event", f"{PLATFORM} OR org_id = {ORG}")}

        CREATE VIEW bridge_org AS
            SELECT id, tenant_id, name, status, business_profile ->> 'timezone' AS time_zone FROM org;

        CREATE FUNCTION bridge_agent_changed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('dcs_bridge', NEW.id::text);
            RETURN NULL;
        END $$;
        CREATE TRIGGER bridge_agent_changed AFTER UPDATE OF status, connection_id ON bridge_agent
            FOR EACH ROW WHEN ((OLD.status, OLD.connection_id) IS DISTINCT FROM (NEW.status, NEW.connection_id))
            EXECUTE FUNCTION bridge_agent_changed();

        GRANT SELECT ON bridge_agent TO dcs_control_app;
        GRANT UPDATE (status, revoked_at, revoked_by, offline_notified_at) ON bridge_agent TO dcs_control_app;
        GRANT SELECT, INSERT, DELETE ON bridge_pairing TO dcs_control_app;
        GRANT SELECT (hour), DELETE ON bridge_pairing_try TO dcs_control_app;
        GRANT SELECT, DELETE ON bridge_event TO dcs_control_app;

        GRANT USAGE ON SCHEMA public TO dcs_control_bridge;
        GRANT SELECT ON bridge_org, platform_setting TO dcs_control_bridge;
        GRANT SELECT, INSERT ON bridge_agent TO dcs_control_bridge;
        GRANT UPDATE (hostname, os, architecture, os_version, version, cert_fingerprint, cert_not_after,
            renewed_fingerprint, renewed_not_after, connection_id, connected_at, last_seen_at, paused, running_jobs,
            spool_bytes, resources) ON bridge_agent TO dcs_control_bridge;
        GRANT SELECT, UPDATE (used_at, agent_id) ON bridge_pairing TO dcs_control_bridge;
        GRANT SELECT, INSERT, UPDATE ON bridge_pairing_try TO dcs_control_bridge;
        GRANT INSERT ON bridge_event TO dcs_control_bridge;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        REVOKE ALL ON platform_setting FROM dcs_control_bridge;
        REVOKE USAGE ON SCHEMA public FROM dcs_control_bridge;
        DROP VIEW IF EXISTS bridge_org;
        DROP TABLE IF EXISTS bridge_event, bridge_pairing_try, bridge_pairing, bridge_agent;
        DROP FUNCTION IF EXISTS bridge_agent_changed();
        """
    )
