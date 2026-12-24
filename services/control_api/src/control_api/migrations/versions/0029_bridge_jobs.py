"""Phase 5 (P5-T3d, ADR-0160): what DCS asks a paired machine for, and the pieces of its answer.

* ``bridge_job``    one job for one agent about one of its resources (``contracts/bridge/v1/bridge.proto``). ``spec`` is
  the serialized ``Job`` whose ID, attempt, resource and deadline are this row's. The acquire worker writes it
  ``waiting``; the relay replica that holds the agent's connection sends it (``sent``), and again as the next
  ``attempt`` when a new connection shows the agent no longer has it; it keeps the agent's ``JobFinished`` as
  ``result`` (``finished``). Whoever wrote the job may give it up (``cancelled``). ``next_index``: every piece before it
  is stored, ``received`` bytes together. A job not sent by ``send_by``, or not done by ``deadline``, is not sent any
  more.
* ``bridge_chunk``  a stored piece: its number, size, hash and compression. The piece itself is in the tenant's Bridge
  staging (``dcs_contracts.workflows.bridge_chunk_key``) until the acquire worker has read it.

``dcs_control_bridge`` may move a job along, column by column, and add pieces: **it can neither make a job nor change
what one asks for**. ``dcs_control_acquire`` makes jobs, gives them up and reads pieces; it sees which agents its
organisation has, and what each lets DCS read. The control worker's sweep deletes old jobs.

A job that waits or was given up is told to every relay replica at once, as an agent's change is (``NOTIFY
dcs_bridge`` with the agent's ID).

``upload.channel`` takes ``bridge``, and so does ``sync_run.trigger``: a file a paired machine sent, made an upload by the
control worker and ingested as any upload is (as ``drive``, 0026).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-24
"""

from __future__ import annotations

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

PLATFORM = "current_setting('app.scope', true) = 'platform'"
ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
KINDS = "'list_tally_companies','export_tally','discover_tables','read_table','collect_files'"
OUTCOMES = "'succeeded','partial','failed','cancelled','unchanged'"
CHANNELS = "'upload','email','sftp','concierge','drive'"
TRIGGERS = "'upload','email','sftp','schedule','manual','concierge','webhook','drive'"


def _rls(table: str, using: str) -> str:
    return f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY {table}_scope ON {table} USING ({using}) WITH CHECK ({using});
    """


def _allowed(channels: str, triggers: str) -> str:
    return f"""
        ALTER TABLE upload DROP CONSTRAINT upload_channel_check;
        ALTER TABLE upload ADD CONSTRAINT upload_channel_check CHECK (channel IN ({channels}));
        ALTER TABLE sync_run DROP CONSTRAINT sync_run_trigger_check;
        ALTER TABLE sync_run ADD CONSTRAINT sync_run_trigger_check CHECK (trigger IN ({triggers}));
    """


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE bridge_job (
            id           uuid PRIMARY KEY,
            org_id       uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            agent_id     uuid NOT NULL REFERENCES bridge_agent(id) ON DELETE CASCADE,
            source_id    uuid REFERENCES source(id) ON DELETE CASCADE,
            sync_run_id  uuid REFERENCES sync_run(id) ON DELETE CASCADE,
            resource_id  uuid NOT NULL,
            kind         text NOT NULL CHECK (kind IN ({KINDS})),
            spec         bytea NOT NULL CHECK (octet_length(spec) BETWEEN 1 AND 1048576),
            max_bytes    bigint NOT NULL CHECK (max_bytes > 0),
            created_at   timestamptz NOT NULL DEFAULT now(),
            send_by      timestamptz NOT NULL,
            deadline     timestamptz NOT NULL,
            status       text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting','sent','finished','cancelled')),
            attempt      integer NOT NULL DEFAULT 0 CHECK (attempt >= 0),
            sent_at      timestamptz,
            accepted_at  timestamptz,
            next_index   bigint NOT NULL DEFAULT 0 CHECK (next_index >= 0),
            received     bigint NOT NULL DEFAULT 0 CHECK (received >= 0),
            finished_at  timestamptz,
            outcome      text CHECK (outcome IN ({OUTCOMES})),
            reason       text CHECK (reason ~ '^[a-z][a-z_]{{1,39}}$'),
            result       bytea,
            CHECK (deadline >= send_by),
            CHECK ((status IN ('finished','cancelled')) = (finished_at IS NOT NULL)),
            CHECK ((status = 'finished') = (outcome IS NOT NULL))
        );
        CREATE INDEX bridge_job_open_idx ON bridge_job (agent_id, created_at) WHERE status IN ('waiting','sent');
        CREATE INDEX bridge_job_run_idx ON bridge_job (sync_run_id);
        CREATE INDEX bridge_job_source_idx ON bridge_job (source_id, created_at DESC);
        CREATE INDEX bridge_job_created_idx ON bridge_job (created_at);
        {_rls("bridge_job", f"{PLATFORM} OR org_id = {ORG}")}

        CREATE TABLE bridge_chunk (
            job_id       uuid NOT NULL REFERENCES bridge_job(id) ON DELETE CASCADE,
            attempt      integer NOT NULL CHECK (attempt >= 1),
            index        bigint NOT NULL CHECK (index >= 0),
            org_id       uuid NOT NULL REFERENCES org(id) ON DELETE CASCADE,
            size         integer NOT NULL CHECK (size BETWEEN 1 AND 2097152),
            sha256       bytea NOT NULL CHECK (octet_length(sha256) = 32),
            compression  text NOT NULL CHECK (compression IN ('none','zstd')),
            stored_at    timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (job_id, attempt, index)
        );
        {_rls("bridge_chunk", f"{PLATFORM} OR org_id = {ORG}")}

        CREATE FUNCTION bridge_job_changed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('dcs_bridge', NEW.agent_id::text);
            RETURN NULL;
        END $$;
        CREATE TRIGGER bridge_job_made AFTER INSERT ON bridge_job
            FOR EACH ROW EXECUTE FUNCTION bridge_job_changed();
        CREATE TRIGGER bridge_job_cancelled AFTER UPDATE OF status ON bridge_job
            FOR EACH ROW WHEN (NEW.status = 'cancelled' AND OLD.status <> 'cancelled')
            EXECUTE FUNCTION bridge_job_changed();

        GRANT SELECT (id, org_id, agent_id, resource_id, spec, max_bytes, created_at, send_by, deadline, status, attempt,
            next_index, received, accepted_at) ON bridge_job TO dcs_control_bridge;
        GRANT UPDATE (status, attempt, sent_at, accepted_at, next_index, received, finished_at, outcome, reason, result)
            ON bridge_job TO dcs_control_bridge;
        GRANT INSERT ON bridge_chunk TO dcs_control_bridge;

        GRANT SELECT (id, org_id, status, version, last_seen_at, paused, resources) ON bridge_agent
            TO dcs_control_acquire;
        GRANT SELECT, INSERT ON bridge_job TO dcs_control_acquire;
        GRANT UPDATE (status, finished_at, reason) ON bridge_job TO dcs_control_acquire;
        GRANT SELECT, DELETE ON bridge_chunk TO dcs_control_acquire;

        GRANT SELECT, DELETE ON bridge_job TO dcs_control_app;
        {_allowed(CHANNELS + ",'bridge'", TRIGGERS + ",'bridge'")}
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        DELETE FROM sync_run WHERE trigger = 'bridge';
        DELETE FROM upload WHERE channel = 'bridge';
        {_allowed(CHANNELS, TRIGGERS)}
        REVOKE ALL ON bridge_agent FROM dcs_control_acquire;
        DROP TABLE IF EXISTS bridge_chunk, bridge_job;
        DROP FUNCTION IF EXISTS bridge_job_changed();
        """
    )
