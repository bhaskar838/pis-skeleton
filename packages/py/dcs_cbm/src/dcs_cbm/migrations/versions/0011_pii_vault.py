"""The PII vault: the values behind employee pseudonyms (P2-T9c, SPEC §8.6, ADR-0069).

``core.pii_vault`` holds, for each pseudonym the loader writes into core (``dcs_transform.protect``), the value it
stands for, encrypted with a key derived from the tenant's data key (``sealed``: format byte, key fingerprint, nonce,
AES-256-GCM ciphertext; the associated data names the tenant, entity and field).

Stricter than core: the worker role may only add rows (``INSERT``, which ``ON CONFLICT DO NOTHING`` needs alone), and
no tenant role may read, change or delete them. Re-identifying someone (data-subject requests, §8.7) is a later,
audited path. The data-api's core routes take their tables from the CBM, which does not name this one.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE core.pii_vault (
            pseudonym  text PRIMARY KEY CONSTRAINT pii_vault_pseudonym CHECK (pseudonym ~ '^p_[a-z2-7]{26}$'),
            entity     text NOT NULL,
            field      text NOT NULL,
            sealed     bytea NOT NULL CONSTRAINT pii_vault_sealed CHECK (octet_length(sealed) >= 37),
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    # Default privileges (0001) gave every tenant role access to new core tables; this one keeps INSERT for the
    # worker role and nothing else.
    op.execute(
        """
        DO $$
        DECLARE db text := current_database();
        BEGIN
            EXECUTE format('REVOKE ALL ON core.pii_vault FROM %I, %I, %I', db || '_rw', db || '_ro', db || '_engine_ro');
            EXECUTE format('GRANT INSERT ON core.pii_vault TO %I', db || '_rw');
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS core.pii_vault")
