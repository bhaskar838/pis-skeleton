"""Phase 2 (P2-T3a, ADR-0048): every LLM call is metered.

* ``llm_call``  one row per request the Model Gateway sends to a model (SPEC §11.1), whatever its outcome: what it was
  for (task, prompt version, dataset), where it ran (provider, model, region), how it ended (status, error code) and
  what it cost (tokens, cost in millionths of a US dollar, latency). Never prompt or answer text.

Append-only: the app role may read and insert, never update or delete. Org-scoped with forced row-level security,
like every tenant table here; staff reports read it in platform scope.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE llm_call (
            id              uuid PRIMARY KEY,
            org_id          uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            task            text NOT NULL CHECK (task ~ '^[a-z][a-z0-9_]{{0,40}}$'),
            prompt_version  text NOT NULL CHECK (length(prompt_version) <= 60),
            provider        text NOT NULL CHECK (length(provider) BETWEEN 1 AND 40),
            model           text NOT NULL CHECK (length(model) BETWEEN 1 AND 200),
            region          text NOT NULL CHECK (length(region) BETWEEN 1 AND 30),
            attempt         smallint NOT NULL CHECK (attempt BETWEEN 1 AND 2),
            status          text NOT NULL CHECK (status IN ('ok','invalid','refused','error')),
            tokens_in       integer NOT NULL CHECK (tokens_in >= 0),
            tokens_out      integer NOT NULL CHECK (tokens_out >= 0),
            cost_micros     bigint NOT NULL CHECK (cost_micros >= 0),
            latency_ms      integer NOT NULL CHECK (latency_ms >= 0),
            dataset_id      uuid,
            error           text CHECK (length(error) <= 100),
            ts              timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX llm_call_org_ts_idx ON llm_call (org_id, ts DESC);
        CREATE INDEX llm_call_ts_idx ON llm_call (ts);
        CREATE INDEX llm_call_dataset_idx ON llm_call (dataset_id) WHERE dataset_id IS NOT NULL;

        ALTER TABLE llm_call ENABLE ROW LEVEL SECURITY;
        ALTER TABLE llm_call FORCE ROW LEVEL SECURITY;
        CREATE POLICY llm_call_scope ON llm_call
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT, INSERT ON llm_call TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS llm_call;")
