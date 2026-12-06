"""Phase 1 (P1-T12b2, ADR-0039): each run names its file.

* ``sync_run.upload_id``  the received file a run ingested. ``upload.sync_run_id`` only points at a file's latest
  run, so once a file is retried (or a duplicate forced through) its earlier runs would lose their file. Set by every
  channel when it queues a run; backfilled from ``upload.sync_run_id`` (earlier runs of a forced duplicate stay
  without one). Null for runs that are not about one file (scheduled syncs, Phase 4).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE sync_run ADD COLUMN upload_id uuid REFERENCES upload(id) ON DELETE SET NULL;
        UPDATE sync_run r SET upload_id = u.id FROM upload u WHERE u.sync_run_id = r.id;
        CREATE INDEX sync_run_upload_idx ON sync_run (upload_id) WHERE upload_id IS NOT NULL;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS sync_run_upload_idx;
        ALTER TABLE sync_run DROP COLUMN IF EXISTS upload_id;
        """
    )
