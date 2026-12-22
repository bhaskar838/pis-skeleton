"""Phase 4 (P4-T8a, ADR-0147): a drive's fetched files are uploads.

* ``upload.channel`` takes ``drive``: a file the acquire worker fetched from a drive source and staged, made an upload
  by the control worker (``sources.drive_files``) and ingested as any upload is.
* ``sync_run.trigger`` takes ``drive``: that file's own ingest run.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-22
"""

from __future__ import annotations

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

CHANNELS = "'upload','email','sftp','concierge'"
TRIGGERS = "'upload','email','sftp','schedule','manual','concierge','webhook'"


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE upload DROP CONSTRAINT upload_channel_check;
        ALTER TABLE upload ADD CONSTRAINT upload_channel_check CHECK (channel IN ({CHANNELS},'drive'));
        ALTER TABLE sync_run DROP CONSTRAINT sync_run_trigger_check;
        ALTER TABLE sync_run ADD CONSTRAINT sync_run_trigger_check CHECK (trigger IN ({TRIGGERS},'drive'));
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        DELETE FROM sync_run WHERE trigger = 'drive';
        DELETE FROM upload WHERE channel = 'drive';
        ALTER TABLE upload DROP CONSTRAINT upload_channel_check;
        ALTER TABLE upload ADD CONSTRAINT upload_channel_check CHECK (channel IN ({CHANNELS}));
        ALTER TABLE sync_run DROP CONSTRAINT sync_run_trigger_check;
        ALTER TABLE sync_run ADD CONSTRAINT sync_run_trigger_check CHECK (trigger IN ({TRIGGERS}));
        """
    )
