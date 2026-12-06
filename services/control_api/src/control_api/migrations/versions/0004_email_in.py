"""Phase 1 (P1-T9a, ADR-0036): e-mail-in.

* ``upload.inbound_message_id``  the mail adapter's ID of the message an e-mail upload came from (SES message ID, or
  the dev ``mail-in`` service's own). One upload per message and address: a redelivered message (SQS delivers at
  least once) finds its upload instead of making a second one. Every ``email`` upload has one.
* ``inbound_address`` counters  when the address last received a message, and when and why it last refused one
  (a reason slug, never the sender or the subject), so the upload centre can answer "where is my e-mail?".
  One address per organisation.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE upload
            ADD COLUMN inbound_message_id text
                CHECK (inbound_message_id IS NULL OR length(inbound_message_id) BETWEEN 1 AND 200),
            ADD CONSTRAINT upload_email_message_ck CHECK (channel <> 'email' OR inbound_message_id IS NOT NULL);
        CREATE UNIQUE INDEX upload_inbound_message_uq ON upload (source_id, inbound_message_id)
            WHERE inbound_message_id IS NOT NULL;
        CREATE INDEX upload_source_created_idx ON upload (source_id, created_at DESC);

        ALTER TABLE inbound_address
            ADD COLUMN last_received_at     timestamptz,
            ADD COLUMN last_refused_at      timestamptz,
            ADD COLUMN last_refused_reason  text CHECK (last_refused_reason ~ '^[a-z][a-z-]{1,39}$'),
            ADD COLUMN refused_count        integer NOT NULL DEFAULT 0 CHECK (refused_count >= 0);
        -- One address per organisation (SPEC §5.7: "a unique email-in address per tenant").
        CREATE UNIQUE INDEX inbound_address_org_uq ON inbound_address (org_id);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS inbound_address_org_uq;
        ALTER TABLE inbound_address
            DROP COLUMN IF EXISTS refused_count,
            DROP COLUMN IF EXISTS last_refused_reason,
            DROP COLUMN IF EXISTS last_refused_at,
            DROP COLUMN IF EXISTS last_received_at;
        DROP INDEX IF EXISTS upload_source_created_idx;
        DROP INDEX IF EXISTS upload_inbound_message_uq;
        ALTER TABLE upload
            DROP CONSTRAINT IF EXISTS upload_email_message_ck,
            DROP COLUMN IF EXISTS inbound_message_id;
        """
    )
