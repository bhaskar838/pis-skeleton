"""Phase 2 (P2-T8b2, ADR-0063 §4): Mapping Memory.

* ``mapping_memory``  one row per field of a version a person accepted: the source column's header, its semantic
  type and a signature without values (type, PII class, shares of empty and distinct cells, format), the CBM field
  it became, and the column's embedding from the mapping worker's local model (``vector(384)``, ADR-0060). §6.4:
  metadata only, never a cell value.

Org-scoped with forced row-level security. The mapping worker (``dcs_control_mapping``) writes an organisation's
rows; the app role may read and delete them (staff statistics, M-07; offboarding). Reading other organisations'
memories (§6.4: cross-tenant, metadata only, with the tenant opt-out in G-05) is P2-T8c's and gets its own policy.

pgvector is not a trusted extension, so ``control_api.bootstrap`` creates it as the admin before migrating; this
revision only checks that it is there.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
DIMENSIONS = 384


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                RAISE EXCEPTION 'pgvector is missing: control_api.bootstrap creates it as the admin';
            END IF;
        END $$
        """
    )
    op.execute(
        f"""
        CREATE TABLE mapping_memory (
            org_id         uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            spec_id        uuid NOT NULL,
            entity         text NOT NULL CHECK (entity ~ '^[a-z][a-z0-9_]{{0,62}}$'),
            field          text NOT NULL CHECK (field ~ '^[a-z][a-z0-9_]{{0,62}}$'),
            column_name    text NOT NULL CHECK (length(column_name) BETWEEN 1 AND 300),
            semantic_type  text CHECK (length(semantic_type) <= 60),
            signature      jsonb NOT NULL CHECK (jsonb_typeof(signature) = 'object'
                                                 AND pg_column_size(signature) <= 2048),
            embedding      vector({DIMENSIONS}) NOT NULL,
            model          text NOT NULL CHECK (length(model) BETWEEN 1 AND 200),
            created_at     timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (org_id, spec_id, entity, field)
        );
        CREATE INDEX mapping_memory_embedding_idx ON mapping_memory USING hnsw (embedding vector_cosine_ops);

        ALTER TABLE mapping_memory ENABLE ROW LEVEL SECURITY;
        ALTER TABLE mapping_memory FORCE ROW LEVEL SECURITY;
        CREATE POLICY mapping_memory_scope ON mapping_memory
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT, DELETE ON mapping_memory TO dcs_control_app;
        GRANT SELECT, INSERT ON mapping_memory TO dcs_control_mapping;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS mapping_memory;")
