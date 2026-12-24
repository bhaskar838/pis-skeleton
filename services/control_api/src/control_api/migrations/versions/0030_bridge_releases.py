"""Phase 5 (P5-T4c, ADR-0169): the Bridge Agent's releases, and how each machine stands with one.

* ``bridge_release``  a release DCS signed: its manifest (the exact bytes that were signed), the signature and the key's
  ID, and how far it is rolled out: to ``rollout_percent`` machines in a hundred while it is ``active``. Platform rows.
* ``bridge_agent.update_*``  the release a machine was last offered and how it stood with it
  (``contracts/bridge/v1/bridge.proto``'s ``UpdatePhase``).
* ``bridge_event.kind``  takes ``updated`` (a machine connected with another version) and ``update_rolled_back``.

``dcs_control_bridge`` reads releases and keeps ``update_*`` current: **it can neither add a release nor change a
rollout**, and an agent checks the signature itself, with keys the relay does not have.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-24
"""

from __future__ import annotations

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
VERSION = r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(-[0-9A-Za-z.]{1,32})?$"
PHASES = "'waiting','installed','rolled_back','refused_signature','refused_hash','refused_downgrade','download_failed'"
KINDS = "'paired','certificate_renewed'"


def _kinds(kinds: str) -> str:
    return f"""
        ALTER TABLE bridge_event DROP CONSTRAINT bridge_event_kind_check;
        ALTER TABLE bridge_event ADD CONSTRAINT bridge_event_kind_check CHECK (kind IN ({kinds}));
    """


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE bridge_release (
            version          text PRIMARY KEY CHECK (version ~ '{VERSION}'),
            manifest         bytea NOT NULL CHECK (octet_length(manifest) BETWEEN 1 AND 65536),
            signature        bytea NOT NULL CHECK (octet_length(signature) BETWEEN 1 AND 256),
            key_id           text NOT NULL CHECK (key_id ~ '^[a-z0-9-]{{1,32}}$'),
            status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','withdrawn')),
            rollout_percent  integer NOT NULL DEFAULT 0 CHECK (rollout_percent BETWEEN 0 AND 100),
            imported_by      text NOT NULL,
            imported_at      timestamptz NOT NULL DEFAULT now(),
            changed_at       timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE bridge_release ENABLE ROW LEVEL SECURITY;
        ALTER TABLE bridge_release FORCE ROW LEVEL SECURITY;
        CREATE POLICY bridge_release_scope ON bridge_release USING ({PLATFORM}) WITH CHECK ({PLATFORM});

        ALTER TABLE bridge_agent
            ADD COLUMN update_version text CHECK (update_version ~ '{VERSION}'),
            ADD COLUMN update_phase text CHECK (update_phase IN ({PHASES})),
            ADD COLUMN update_at timestamptz,
            ADD CONSTRAINT bridge_agent_update_check
                CHECK (num_nonnulls(update_version, update_phase, update_at) IN (0, 3));
        {_kinds(f"{KINDS},'updated','update_rolled_back'")}

        GRANT SELECT, INSERT, UPDATE (status, rollout_percent, changed_at) ON bridge_release TO dcs_control_app;
        GRANT SELECT (manifest, signature, key_id, status, rollout_percent) ON bridge_release TO dcs_control_bridge;
        GRANT UPDATE (update_version, update_phase, update_at) ON bridge_agent TO dcs_control_bridge;
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        DELETE FROM bridge_event WHERE kind IN ('updated','update_rolled_back');
        {_kinds(KINDS)}
        ALTER TABLE bridge_agent
            DROP COLUMN update_version, DROP COLUMN update_phase, DROP COLUMN update_at;
        DROP TABLE bridge_release;
        """
    )
