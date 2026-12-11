"""Live dry-run previews for the Mapping Workbench (P2-T13b2b, ADR-0073).

``mapping.dry_run_preview`` holds one live dry run of a mapping a person is editing: its value-free summary and the
sample rows before and after (``dcs_transform.DryRun.preview``: the Bronze columns as read, the target's fields as
core would hold them, with secret fields as their hint and pseudonymous ones as pseudonyms). Values never travel
through a workflow (ADR-0062): the transform worker writes the rows here as ``<tenant>_rw`` and the data-api reads
them as ``<tenant>_ro`` for the person who asked. A preview lives for an hour; the worker deletes older ones each
time it writes one, and never changes one.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE mapping.dry_run_preview (
            id           uuid PRIMARY KEY,
            dataset_id   uuid NOT NULL REFERENCES raw_registry.raw_dataset (id),
            requested_by text NOT NULL CONSTRAINT dry_run_preview_person CHECK (requested_by ~ '^user:[0-9a-f-]{36}$'),
            created_at   timestamptz NOT NULL DEFAULT now(),
            summary      jsonb NOT NULL CONSTRAINT dry_run_preview_summary CHECK (jsonb_typeof(summary) = 'object'),
            rows         jsonb NOT NULL CONSTRAINT dry_run_preview_rows CHECK (jsonb_typeof(rows) = 'array')
        )
        """
    )
    op.execute("CREATE INDEX dry_run_preview_created ON mapping.dry_run_preview (created_at)")
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format('REVOKE UPDATE, TRUNCATE ON mapping.dry_run_preview FROM %I', current_database() || '_rw');
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS mapping.dry_run_preview")
