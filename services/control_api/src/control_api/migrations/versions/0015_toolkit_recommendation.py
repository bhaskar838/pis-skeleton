"""Phase 3 (P3-T5b1, ADR-0092): toolkit recommendations (SPEC §7.3, §11.1).

``toolkit_recommendation`` keeps every version of an organisation's recommendation: what the assessment made of each
tool (status, relevance and its factors, what it lacks, the explanation) in ``items``, with what it was made from:

* the DRP it read, by the snapshot's ``content_hash`` and ``generated_at`` (null before the first load);
* the Business Profile's ``profile_version``;
* the scorer's name, the thresholds and the primary cap (``settings``);
* the tool versions it assessed (``tools``).

``content_hash`` is over the items and settings: an assessment that would say the same adds no version. Rows are
org-scoped and append-only for the app role, like ``llm_call``.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-13
"""

from __future__ import annotations

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE toolkit_recommendation (
            id                uuid PRIMARY KEY,
            org_id            uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            version           integer NOT NULL CHECK (version >= 1),
            drp_hash          text CHECK (drp_hash ~ '^sha256:[0-9a-f]{{64}}$'),
            drp_generated_at  timestamptz,
            profile_version   integer NOT NULL,
            scorer            text NOT NULL CHECK (length(scorer) BETWEEN 1 AND 60),
            settings          jsonb NOT NULL CHECK (jsonb_typeof(settings) = 'object'),
            tools             jsonb NOT NULL CHECK (jsonb_typeof(tools) = 'object'),
            items             jsonb NOT NULL CHECK (jsonb_typeof(items) = 'array'),
            content_hash      text NOT NULL CHECK (content_hash ~ '^sha256:[0-9a-f]{{64}}$'),
            reasons           text[] NOT NULL DEFAULT '{{}}',
            created_at        timestamptz NOT NULL DEFAULT now(),
            UNIQUE (org_id, version)
        );

        ALTER TABLE toolkit_recommendation ENABLE ROW LEVEL SECURITY;
        ALTER TABLE toolkit_recommendation FORCE ROW LEVEL SECURITY;
        CREATE POLICY toolkit_recommendation_scope ON toolkit_recommendation
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT, INSERT ON toolkit_recommendation TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS toolkit_recommendation;")
