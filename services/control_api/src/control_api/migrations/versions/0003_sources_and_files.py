"""Phase 1 (Floor 1a): sources, sync runs, received files, consent, e-mail-in, SFTP keys and concierge cases.

* ``source``           one configured data source per row (SPEC §11.1). Phase 1 uses the file channels (``upload``,
  ``email``, ``sftp``); later phases add the others. ``config`` never holds secrets (those go to ``credential``).
* ``sync_run``         one acquisition run (for files: one ingest of one received file).
* ``upload``           every file that reaches DCS, whatever the channel. Browser uploads start with a single-use
  ticket (only its SHA-256 is stored); tusd writes the bytes to staging, the ingest workflow copies them to the
  tenant's landing zone and records size and checksum (duplicates are detected per org by checksum).
* ``consent_record``   versioned consent per purpose and optionally per source (SPEC §8, P8).
* ``inbound_address``  the tenant's e-mail-in address (local part, globally unique) and its sender allowlist.
* ``sftp_key``         public keys the tenant registered for the SFTP drop (fingerprint unique per org).
* ``concierge_case``   work for DCS staff (M-08), e.g. a format we cannot parse yet; visible to the tenant.

Every table is org-scoped with forced row-level security: platform scope (staff routes, system workflows) or the
active org. data-api's read-only role may read ``source`` and ``sync_run`` (names and run status for the inventory).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"

CHANNELS = "'upload','email','sftp','api','database','bridge','browser','concierge'"

TABLES_SQL = f"""
CREATE TABLE source (
    id              uuid PRIMARY KEY,
    org_id          uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    catalog_id      text,
    channel         text NOT NULL CHECK (channel IN ({CHANNELS})),
    name            text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    config          jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    status          text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','error','deleted')),
    schedule        jsonb,
    last_sync_at    timestamptz,
    freshness_slo   interval,
    created_by      uuid,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz
);
CREATE UNIQUE INDEX source_org_name_uq ON source (org_id, lower(name)) WHERE status <> 'deleted';
CREATE INDEX source_org_channel_idx ON source (org_id, channel);

ALTER TABLE credential ADD CONSTRAINT credential_source_fk
    FOREIGN KEY (source_id) REFERENCES source(id) ON DELETE CASCADE;

CREATE TABLE sync_run (
    id           uuid PRIMARY KEY,
    org_id       uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    source_id    uuid NOT NULL REFERENCES source(id) ON DELETE CASCADE,
    workflow_id  text,
    trigger      text NOT NULL CHECK (trigger IN ('upload','email','sftp','schedule','manual','concierge')),
    status       text NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued','running','succeeded','partial','failed','quarantined','cancelled')),
    started_at   timestamptz,
    finished_at  timestamptz,
    stats        jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    error        jsonb,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sync_run_source_idx ON sync_run (source_id, created_at DESC);
CREATE INDEX sync_run_org_idx ON sync_run (org_id, created_at DESC);

CREATE TABLE upload (
    id                 uuid PRIMARY KEY,
    org_id             uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    source_id          uuid NOT NULL REFERENCES source(id) ON DELETE CASCADE,
    channel            text NOT NULL CHECK (channel IN ('upload','email','sftp','concierge')),
    created_by         uuid,
    filename           text NOT NULL CHECK (length(filename) BETWEEN 1 AND 255),
    content_type       text,
    declared_size      bigint CHECK (declared_size >= 0),
    ticket_hash        bytea UNIQUE,
    ticket_expires_at  timestamptz,
    tus_id             text UNIQUE,
    staging_key        text,
    landing_key        text,
    size               bigint CHECK (size >= 0),
    sha256             text CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
    status             text NOT NULL DEFAULT 'ticketed'
                       CHECK (status IN ('ticketed','uploading','uploaded','ingesting','ingested','duplicate',
                                         'quarantined','failed','expired','cancelled')),
    duplicate_of       uuid REFERENCES upload(id) ON DELETE SET NULL,
    force_reingest     boolean NOT NULL DEFAULT false,
    sync_run_id        uuid REFERENCES sync_run(id) ON DELETE SET NULL,
    error              jsonb,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz,
    CHECK (channel <> 'upload' OR (ticket_hash IS NOT NULL AND ticket_expires_at IS NOT NULL))
);
CREATE INDEX upload_org_created_idx ON upload (org_id, created_at DESC);
CREATE INDEX upload_org_sha_idx ON upload (org_id, sha256) WHERE sha256 IS NOT NULL;
CREATE INDEX upload_org_active_idx ON upload (org_id) WHERE status IN ('ticketed','uploading','uploaded','ingesting');

CREATE TABLE consent_record (
    id          uuid PRIMARY KEY,
    org_id      uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    source_id   uuid REFERENCES source(id) ON DELETE CASCADE,
    purpose     text NOT NULL CHECK (purpose ~ '^[a-z][a-z_]{{1,39}}$'),
    version     text NOT NULL CHECK (length(version) BETWEEN 1 AND 40),
    details     jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    granted_by  uuid NOT NULL,
    granted_at  timestamptz NOT NULL DEFAULT now(),
    revoked_by  uuid,
    revoked_at  timestamptz
);
CREATE INDEX consent_org_purpose_idx ON consent_record (org_id, purpose, granted_at DESC);

CREATE TABLE inbound_address (
    id               uuid PRIMARY KEY,
    org_id           uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    source_id        uuid NOT NULL UNIQUE REFERENCES source(id) ON DELETE CASCADE,
    local_part       text NOT NULL UNIQUE CHECK (local_part ~ '^[a-z0-9][a-z0-9.-]{{2,63}}$'),
    allowed_senders  citext[] NOT NULL DEFAULT '{{}}',
    status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
    created_by       uuid,
    created_at       timestamptz NOT NULL DEFAULT now(),
    rotated_at       timestamptz
);

CREATE TABLE sftp_key (
    id            uuid PRIMARY KEY,
    org_id        uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    source_id     uuid NOT NULL REFERENCES source(id) ON DELETE CASCADE,
    name          text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    public_key    text NOT NULL CHECK (length(public_key) BETWEEN 16 AND 16384),
    fingerprint   text NOT NULL CHECK (fingerprint ~ '^SHA256:[A-Za-z0-9+/]{{43}}$'),
    status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
    created_by    uuid,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_used_at  timestamptz,
    revoked_at    timestamptz
);
CREATE UNIQUE INDEX sftp_key_org_fp_uq ON sftp_key (org_id, fingerprint) WHERE status = 'active';

CREATE TABLE concierge_case (
    id           uuid PRIMARY KEY,
    org_id       uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
    source_id    uuid REFERENCES source(id) ON DELETE SET NULL,
    kind         text NOT NULL CHECK (kind ~ '^[a-z][a-z_]{{1,39}}$'),
    status       text NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open','in_progress','waiting_tenant','resolved','closed')),
    assignee     text,
    payload      jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz,
    resolved_at  timestamptz
);
CREATE INDEX concierge_case_status_idx ON concierge_case (status, created_at);
CREATE INDEX concierge_case_org_idx ON concierge_case (org_id, created_at DESC);
"""

ORG_SCOPED = (
    "source",
    "sync_run",
    "upload",
    "consent_record",
    "inbound_address",
    "sftp_key",
    "concierge_case",
)


def _rls(table: str) -> str:
    using = f"{PLATFORM} OR org_id = {ORG}"
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;\n"
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;\n"
        f"CREATE POLICY {table}_scope ON {table} USING ({using}) WITH CHECK ({using});\n"
    )


RLS_SQL = "\n".join(_rls(t) for t in ORG_SCOPED)

GRANTS_SQL = f"""
GRANT SELECT, INSERT, UPDATE, DELETE ON {", ".join(ORG_SCOPED)} TO dcs_control_app;
GRANT SELECT ON source, sync_run TO dcs_control_reader;
"""


def upgrade() -> None:
    op.execute(TABLES_SQL)
    op.execute(RLS_SQL)
    op.execute(GRANTS_SQL)


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE credential DROP CONSTRAINT IF EXISTS credential_source_fk;
        DROP TABLE IF EXISTS concierge_case, sftp_key, inbound_address, consent_record, upload, sync_run, source
            CASCADE;
        """
    )
