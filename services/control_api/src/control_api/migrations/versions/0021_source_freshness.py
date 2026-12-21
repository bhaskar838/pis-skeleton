"""Phase 4 (P4-T6a, ADR-0125): sync schedules and freshness of API sources.

* ``source.stale_notified_at``  when the source's managers were told it went stale (``source.stale``): set once per
  episode by the control worker's freshness sweep, cleared when a sync lands again. What S-01 and S-08 show is worked
  out from the schedule and the last sync whenever they ask; this column only keeps the notice from repeating.

A source's schedule was already ``source.schedule`` (null: the panel's default interval; ``{"every_minutes": n}``;
``{"every_minutes": null}``: no scheduled syncs). The acquire worker's column grants (migration 0019) do not change.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE source ADD COLUMN stale_notified_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE source DROP COLUMN IF EXISTS stale_notified_at")
