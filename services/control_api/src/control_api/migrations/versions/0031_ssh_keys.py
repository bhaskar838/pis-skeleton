"""Phase 5 (P5-T2b, ADR-0175): DCS's key to the SSH server a database is reached through.

* ``credential``  the acquire worker's policies (migration 0022) admit a fourth kind of its sources' credentials,
  ``ssh_key``: the private half of the pair the worker makes for the source, which signs in to the owner's SSH server.
  One per source, as every source kind (``credential_source_kind_uq``).

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

KINDS = "kind IN ('source_auth', 'oauth_token', 'webhook_secret', 'ssh_key') AND source_id IS NOT NULL"
EARLIER = "kind IN ('source_auth', 'oauth_token', 'webhook_secret') AND source_id IS NOT NULL"


def _policies(kinds: str) -> str:
    return f"""
        SELECT set_config('app.scope', 'platform', true);  -- the tables' forced RLS applies to their owner too
        DROP POLICY IF EXISTS credential_acquire_update ON credential;
        DROP POLICY IF EXISTS credential_acquire_insert ON credential;
        DROP POLICY IF EXISTS credential_acquire_read ON credential;
        CREATE POLICY credential_acquire_read ON credential AS RESTRICTIVE FOR SELECT TO dcs_control_acquire
            USING ({kinds});
        CREATE POLICY credential_acquire_insert ON credential AS RESTRICTIVE FOR INSERT TO dcs_control_acquire
            WITH CHECK ({kinds});
        CREATE POLICY credential_acquire_update ON credential AS RESTRICTIVE FOR UPDATE TO dcs_control_acquire
            USING ({kinds}) WITH CHECK ({kinds});
        """


def upgrade() -> None:
    op.execute(_policies(KINDS))


def downgrade() -> None:
    op.execute(_policies(EARLIER))
