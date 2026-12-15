"""Phase 3 (P3-T6a, ADR-0093): tool activations (SPEC §7.4, §11.1).

``tool_activation`` is one row per organisation and tool: the tool is in the organisation's toolkit.

* ``tier`` is ``PRIMARY`` (included in the plan, counted against its primary cap) or ``ADDON`` (a paid add-on; free
  where the panel says so until P8).
* ``pinned_version`` is the minor version it was activated at (``1.4``): runs use that minor's newest released patch,
  and a new minor or major is taken only by activating again.
* ``recommendation_version`` is the recommendation the activation followed.
* ``status``: ``active``, or ``paused`` (P3-T7d's schedules).
* ``schedule`` is P3-T7d's.

Rows are org-scoped. The app role may read, add and update them, never delete one: an activation that ends is a
status, so its history stays in the audit chain and the row.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-13
"""

from __future__ import annotations

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE tool_activation (
            id                      uuid PRIMARY KEY,
            org_id                  uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            tool_id                 text NOT NULL REFERENCES tool(id),
            pinned_version          text NOT NULL CHECK (pinned_version ~ '^(0|[1-9][0-9]{{0,5}})\\.(0|[1-9][0-9]{{0,5}})$'),
            tier                    text NOT NULL CHECK (tier IN ('PRIMARY', 'ADDON')),
            status                  text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
            schedule                jsonb CHECK (schedule IS NULL OR jsonb_typeof(schedule) = 'object'),
            recommendation_version  integer NOT NULL CHECK (recommendation_version >= 1),
            activated_by            text NOT NULL CHECK (length(activated_by) BETWEEN 1 AND 80),
            activated_at            timestamptz NOT NULL DEFAULT now(),
            updated_at              timestamptz NOT NULL DEFAULT now(),
            UNIQUE (org_id, tool_id)
        );

        ALTER TABLE tool_activation ENABLE ROW LEVEL SECURITY;
        ALTER TABLE tool_activation FORCE ROW LEVEL SECURITY;
        CREATE POLICY tool_activation_scope ON tool_activation
            USING ({PLATFORM} OR org_id = {ORG}) WITH CHECK ({PLATFORM} OR org_id = {ORG});

        GRANT SELECT, INSERT, UPDATE ON tool_activation TO dcs_control_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tool_activation;")
