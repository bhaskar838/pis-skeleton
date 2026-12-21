"""Phase 4 (P4-T3a, ADR-0129): the Acquisition Plan, one row per tool an organisation listed (SPEC §5.2, §11.1).

* ``acquisition_plan_item``  what the Acquisition Router decided for one tool: the tool as the owner named it
  (``tool_label``), the catalog entry it is (picked in O-02's search, or its name typed exactly) or the one a match
  suggests (never taken without the owner), the channel the rules pick and what else is offered, the API's coverage
  and the objects it misses, the effort, and how far the owner has got (``status``, ``source_id``). ``key`` is the
  entry's ID, or ``free:`` and the name as a search compares it, once per organisation, so listing the tools again
  updates their rows and keeps what was connected. RLS scopes rows to the organisation.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
CHANNEL = "'API','DATABASE','FILE','BROWSER','BRIDGE','CONCIERGE'"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE acquisition_plan_item (
            id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id         uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            key            text NOT NULL CHECK (length(key) BETWEEN 1 AND 130),
            position       integer NOT NULL CHECK (position >= 0),
            tool_label     text NOT NULL CHECK (length(tool_label) BETWEEN 1 AND 120),
            deployment     text CHECK (deployment IN ('cloud','desktop','self_hosted')),
            catalog_id     text REFERENCES connector_catalog(id),
            match          text NOT NULL CHECK (match IN ('picked','name','none')),
            suggested_id   text REFERENCES connector_catalog(id),
            suggested_by   text CHECK (suggested_by IN ('trigram','model')),
            candidate_id   uuid REFERENCES catalog_candidate(id) ON DELETE SET NULL,
            channel        text NOT NULL CHECK (channel IN ({CHANNEL})),
            complement     text CHECK (complement IN ({CHANNEL})),
            options        text[] NOT NULL DEFAULT '{{}}',
            coverage       text CHECK (coverage IN ('FULL','PARTIAL','EVENTS_ONLY','EXPORT_ONLY','NONE')),
            missing        jsonb NOT NULL DEFAULT '[]',
            effort         text NOT NULL CHECK (effort IN ('LOW','MED','HIGH')),
            connector_id   text,
            recipe_id      text,
            guide_id       text,
            status         text NOT NULL DEFAULT 'planned' CHECK (status IN ('planned','connected','skipped')),
            source_id      uuid REFERENCES source(id) ON DELETE SET NULL,
            created_at     timestamptz NOT NULL DEFAULT now(),
            updated_at     timestamptz NOT NULL DEFAULT now(),
            UNIQUE (org_id, key),
            CHECK ((match = 'none') = (catalog_id IS NULL)),
            CHECK ((suggested_id IS NULL) = (suggested_by IS NULL)),
            CHECK (match = 'none' OR suggested_id IS NULL),
            CHECK (jsonb_typeof(missing) = 'array')
        );
        CREATE INDEX acquisition_plan_item_org_ix ON acquisition_plan_item (org_id, position);
        ALTER TABLE acquisition_plan_item ENABLE ROW LEVEL SECURITY;
        ALTER TABLE acquisition_plan_item FORCE ROW LEVEL SECURITY;
        CREATE POLICY acquisition_plan_item_scope ON acquisition_plan_item
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});
        GRANT SELECT, INSERT, UPDATE, DELETE ON acquisition_plan_item TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS acquisition_plan_item;")
