"""Phase 4 (P4-T2a, ADR-0128): the connector catalog and the names people typed that it did not know.

* ``connector_catalog``  every system DCS knows of (SPEC §5.3, §11.1), from the release's ``catalog/seed/*.yaml``,
  which ``control_api.bootstrap`` loads at every deploy. The seed is the truth for everything it says: its document
  (``spec``) and the columns read from it (names, categories, deployment, the API's coverage, the connector, the
  evidence) are written by the load alone, as the owner in platform scope. ``enabled`` is the operator's (M-04,
  P4-T2b) and the load never touches it; an entry a release no longer carries keeps its row, ``in_release`` false, so
  what points at it still resolves. ``names`` are the lower-cased names a search compares by trigram (the display
  name, the ID in words, the aliases); ``search`` is the text search over them, the categories and the objects. A
  platform table every scope reads, like ``connector_version``.
* ``catalog_candidate``  a tool an organisation named that the catalog did not know (SPEC §11.1; P4-T3 writes them,
  M-04 triages them): the name as typed, once per organisation and name as a search compares it (``name_key``), a
  guess at the entry it means, and where triage left it. RLS scopes rows to the organisation; staff read them in
  platform scope.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE connector_catalog (
            id               text PRIMARY KEY CHECK (id ~ '^[a-z][a-z0-9_]{{1,47}}$'),
            display_name     text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 80),
            categories       text[] NOT NULL CHECK (cardinality(categories) > 0),
            deployment       text NOT NULL CHECK (deployment IN ('cloud','desktop','self_hosted','hybrid')),
            coverage         text NOT NULL
                             CHECK (coverage IN ('FULL','PARTIAL','EVENTS_ONLY','EXPORT_ONLY','NONE')),
            connector_id     text CHECK (connector_id ~ '^[a-z][a-z0-9_]{{1,47}}$'),
            names            text[] NOT NULL CHECK (cardinality(names) > 0),
            spec             jsonb NOT NULL,
            seed_sha256      text NOT NULL CHECK (seed_sha256 ~ '^[0-9a-f]{{64}}$'),
            verified_source  text,
            verified_at      date,
            search           tsvector NOT NULL,
            enabled          boolean NOT NULL DEFAULT true,
            in_release       boolean NOT NULL DEFAULT true,
            loaded_at        timestamptz NOT NULL DEFAULT now(),
            created_at       timestamptz NOT NULL DEFAULT now(),
            CHECK ((verified_source IS NULL) = (verified_at IS NULL)),
            CHECK (coverage <> 'FULL' OR verified_source IS NOT NULL)
        );
        CREATE INDEX connector_catalog_search_ix ON connector_catalog USING gin (search);
        CREATE INDEX connector_catalog_categories_ix ON connector_catalog USING gin (categories);
        ALTER TABLE connector_catalog ENABLE ROW LEVEL SECURITY;
        ALTER TABLE connector_catalog FORCE ROW LEVEL SECURITY;
        CREATE POLICY connector_catalog_read ON connector_catalog FOR SELECT USING (true);
        CREATE POLICY connector_catalog_insert ON connector_catalog FOR INSERT WITH CHECK ({PLATFORM});
        CREATE POLICY connector_catalog_update ON connector_catalog FOR UPDATE USING ({PLATFORM}) WITH CHECK ({PLATFORM});
        GRANT SELECT ON connector_catalog TO dcs_control_app;
        GRANT UPDATE (enabled) ON connector_catalog TO dcs_control_app;

        CREATE TABLE catalog_candidate (
            id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id            uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            raw_name          text NOT NULL CHECK (length(raw_name) BETWEEN 1 AND 120),
            name_key          text NOT NULL CHECK (length(name_key) BETWEEN 1 AND 120),
            normalized_guess  text REFERENCES connector_catalog(id),
            status            text NOT NULL DEFAULT 'new'
                              CHECK (status IN ('new','merged','researching','rejected')),
            created_at        timestamptz NOT NULL DEFAULT now(),
            updated_at        timestamptz NOT NULL DEFAULT now(),
            UNIQUE (org_id, name_key)
        );
        CREATE INDEX catalog_candidate_org_ix ON catalog_candidate (org_id, created_at);
        CREATE INDEX catalog_candidate_status_ix ON catalog_candidate (status, created_at);
        ALTER TABLE catalog_candidate ENABLE ROW LEVEL SECURITY;
        ALTER TABLE catalog_candidate FORCE ROW LEVEL SECURITY;
        CREATE POLICY catalog_candidate_scope ON catalog_candidate
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});
        GRANT SELECT, INSERT ON catalog_candidate TO dcs_control_app;
        GRANT UPDATE (normalized_guess, status, updated_at) ON catalog_candidate TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS catalog_candidate;
        DROP TABLE IF EXISTS connector_catalog;
        """
    )
