"""The worker role may create temporary tables (P2-T9b1, ADR-0046).

The transform loader copies each entity's stage rows into a temporary table (dropped at commit) and writes ``core``
from it with set-based SQL. Provisioning revokes every database privilege from PUBLIC, so ``<tenant>_rw`` gets
``TEMPORARY`` here; temporary tables are private to the session that creates them.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _grant(verb: str, direction: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            EXECUTE format('{verb} TEMPORARY ON DATABASE %I {direction} %I', current_database(), current_database() || '_rw');
        END $$;
        """
    )


def upgrade() -> None:
    _grant("GRANT", "TO")


def downgrade() -> None:
    _grant("REVOKE", "FROM")
