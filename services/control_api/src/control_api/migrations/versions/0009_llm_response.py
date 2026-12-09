"""Phase 2 (P2-T3b2, ADR-0056): the Model Gateway's response cache.

* ``llm_response``  one valid answer per (organisation, key). The key is a SHA-256 over the prompt version, the model
  and the rendered, masked prompt text (``dcs_model_gateway.cache_key``); the text itself is not kept. An answer is
  reused for ``fuel_lines.llm_cache_days``; older rows are ignored and deleted when the organisation's next answer is
  written.

Org-scoped with forced row-level security: an organisation's answers serve only that organisation. The mapping
worker (``dcs_control_mapping``) reads and writes them; the app role may read and delete them (staff, offboarding).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
MAX_ANSWER_BYTES = 262_144


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE llm_response (
            org_id          uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            key             text NOT NULL CHECK (key ~ '^[0-9a-f]{{64}}$'),
            prompt_version  text NOT NULL CHECK (length(prompt_version) <= 60),
            model           text NOT NULL CHECK (length(model) BETWEEN 1 AND 200),
            answer          jsonb NOT NULL CHECK (pg_column_size(answer) <= {MAX_ANSWER_BYTES}),
            created_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, key)
        );
        CREATE INDEX llm_response_org_created_idx ON llm_response (org_id, created_at);

        ALTER TABLE llm_response ENABLE ROW LEVEL SECURITY;
        ALTER TABLE llm_response FORCE ROW LEVEL SECURITY;
        CREATE POLICY llm_response_scope ON llm_response
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT, DELETE ON llm_response TO dcs_control_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON llm_response TO dcs_control_mapping;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS llm_response;")
