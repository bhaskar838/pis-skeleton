"""Phase 2 (P2-T8c, ADR-0063 §5): reading other organisations' Mapping Memory.

``mapping_memory_shared(q, model, min_orgs, min_similarity, k)`` returns, for a column's embedding by ``model``, the
CBM fields that other organisations' people accepted for similar columns: the entity, the field, the best similarity
and how many organisations, and nothing else. No header, no organisation, no version. A field counts only when at
least ``min_orgs`` other organisations (never fewer than two) accepted it for a column this close, so one
organisation's habit, or its mistakes, cannot steer another's mapping, and no answer points at a single organisation.

The function is ``SECURITY DEFINER`` and runs as the table's owner (the migrating role, which no service logs in as).
Row-level security stays forced; one more policy lets the owner read every row, which only this function does. It
leaves out the caller's own organisation (read directly, under its scope) and returns aggregates. Only the mapping
worker's role may run it; no role reads another organisation's rows directly.

An HNSW scan returns at most ``hnsw.ef_search`` rows (40 by default), so the function raises it to ``NEAREST`` while
it reads and puts it back after.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

NEAREST = 200  # rows read through the index before grouping: enough for one column's neighbours
SIGNATURE = "mapping_memory_shared(vector, text, integer, real, integer)"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE POLICY mapping_memory_owner_reads ON mapping_memory FOR SELECT TO dcs_control_owner USING (true);

        CREATE FUNCTION mapping_memory_shared(
            q vector, embedding_model text, min_orgs integer, min_similarity real, k integer
        )
        RETURNS TABLE (entity text, field text, similarity real, orgs integer)
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        #variable_conflict use_column
        DECLARE
            caller uuid := nullif(current_setting('app.org_id', true), '')::uuid;
            ef text := current_setting('hnsw.ef_search', true);
        BEGIN
            PERFORM set_config('hnsw.ef_search', '{NEAREST}', true);
            RETURN QUERY
                WITH near AS (
                    SELECT m.org_id, m.entity, m.field, 1 - (m.embedding <=> q) AS sim
                    FROM mapping_memory m
                    WHERE m.model = embedding_model AND m.org_id IS DISTINCT FROM caller
                    ORDER BY m.embedding <=> q
                    LIMIT {NEAREST}
                )
                SELECT near.entity, near.field, max(near.sim)::real, count(DISTINCT near.org_id)::integer
                FROM near
                WHERE near.sim >= min_similarity
                GROUP BY near.entity, near.field
                HAVING count(DISTINCT near.org_id) >= greatest(min_orgs, 2)
                ORDER BY max(near.sim) DESC, near.entity, near.field
                LIMIT least(greatest(k, 1), 20);
            PERFORM set_config('hnsw.ef_search', coalesce(nullif(ef, ''), '40'), true);
        END
        $$;
        REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION {SIGNATURE} TO dcs_control_mapping;
        """
    )


def downgrade() -> None:
    op.execute(
        f"DROP FUNCTION IF EXISTS {SIGNATURE}; DROP POLICY IF EXISTS mapping_memory_owner_reads ON mapping_memory;"
    )
