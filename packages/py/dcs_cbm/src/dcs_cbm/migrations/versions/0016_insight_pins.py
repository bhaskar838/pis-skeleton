"""Insights pinned for the organisation (P3-T8c2, SPEC §9.2 T-06, ADR-0107).

- ``results.insight_pin``: one row per pinned insight, whoever pinned it and when. A pin is the organisation's, not one
  person's: T-06 shows pinned insights to every member above the feed. Unpinning removes the row; who pinned and
  unpinned what is in the organisation's audit chain (control-api), not here.

The tool runner writes them as ``<tenant>_rw`` (``InsightPinWorkflow`` on queue ``results``: control-api never opens a
tenant DB); the data-api reads them as ``<tenant>_ro``. ``<tenant>_engine_ro`` reads nothing in ``results``
(ADR-0087).

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-16
"""

from __future__ import annotations

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE results.insight_pin (
            insight_id uuid PRIMARY KEY REFERENCES results.insight (id),
            pinned_by  text NOT NULL CONSTRAINT insight_pin_by CHECK (length(pinned_by) BETWEEN 1 AND 128),
            pinned_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX insight_pin_latest ON results.insight_pin (pinned_at DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS results.insight_pin")
