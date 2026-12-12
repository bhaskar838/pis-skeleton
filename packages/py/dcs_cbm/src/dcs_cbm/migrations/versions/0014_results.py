"""Tool results (P3-T7b1, SPEC §7.6, §11.2, plan D9, ADR-0087).

The tool runner writes, as ``<tenant>_rw``:

- ``results.tool_run``: one row per run, from queued to its end. ``failure`` is a reason code, never a tool's words.
- ``results.insight``: the insights of a run's validated InsightResult, one row each, as the tool wrote them.
- ``results.artifact``: the files it declared, with their size and hash; the object itself goes to the tenant's S3
  prefix (P3-T7c).
- ``results.action_proposal``: the proposals it made, open until a person decides.
- ``results.action_decision``: those decisions, append-only. Proposals are stored and decided, never executed.

The data-api reads them as ``<tenant>_ro`` (the baseline's default privileges). ``<tenant>_engine_ro``, and so every
run's login, reads none of them: a tool sees ``engine_api_v1`` only, never another tool's results.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

TOOL_ID = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$"
KEY = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"  # an id inside an InsightResult


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE results.tool_run (
            id              text PRIMARY KEY CONSTRAINT tool_run_id CHECK (id ~ '^run_[0-9a-f]{{32}}$'),
            tool_id         text NOT NULL CONSTRAINT tool_run_tool CHECK (tool_id ~ '{TOOL_ID}'),
            tool_version    text NOT NULL CONSTRAINT tool_run_version CHECK (length(tool_version) BETWEEN 5 AND 32),
            image_digest    text NOT NULL CONSTRAINT tool_run_digest CHECK (image_digest ~ '^sha256:[0-9a-f]{{64}}$'),
            trigger_type    text NOT NULL
                CONSTRAINT tool_run_trigger CHECK (trigger_type IN ('schedule', 'manual', 'event', 'contract_test')),
            triggered_by    text CONSTRAINT tool_run_by CHECK (length(triggered_by) BETWEEN 1 AND 128),
            params          jsonb NOT NULL DEFAULT '{{}}'::jsonb
                CONSTRAINT tool_run_params CHECK (jsonb_typeof(params) = 'object'),
            drp_snapshot_id uuid REFERENCES drp.snapshot (id),
            limits          jsonb NOT NULL CONSTRAINT tool_run_limits CHECK (jsonb_typeof(limits) = 'object'),
            status          text NOT NULL DEFAULT 'queued' CONSTRAINT tool_run_status CHECK (status IN (
                                'queued', 'running', 'succeeded', 'needs_data', 'invalid_params', 'failed', 'timed_out')),
            attempt         integer NOT NULL DEFAULT 1 CONSTRAINT tool_run_attempt CHECK (attempt >= 1),
            progress_pct    integer CONSTRAINT tool_run_pct CHECK (progress_pct BETWEEN 0 AND 100),
            progress_msg    text CONSTRAINT tool_run_msg CHECK (length(progress_msg) <= 500),
            exit_code       integer,
            failure         text CONSTRAINT tool_run_failure CHECK (failure ~ '^[a-z][a-z0-9_]{{0,63}}$'),
            result_status   text
                CONSTRAINT tool_run_result CHECK (result_status IN ('ok', 'partial', 'insufficient_data')),
            result_message  text CONSTRAINT tool_run_message CHECK (length(result_message) <= 1000),
            rejected_lines  integer NOT NULL DEFAULT 0 CONSTRAINT tool_run_rejected CHECK (rejected_lines >= 0),
            seconds         numeric(10, 3) CONSTRAINT tool_run_seconds CHECK (seconds >= 0),
            requested_at    timestamptz NOT NULL DEFAULT now(),
            started_at      timestamptz,
            finished_at     timestamptz
        )
        """
    )
    op.execute("CREATE INDEX tool_run_by_tool ON results.tool_run (tool_id, requested_at DESC)")
    op.execute("CREATE INDEX tool_run_latest ON results.tool_run (requested_at DESC)")
    op.execute(
        f"""
        CREATE TABLE results.insight (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id     text NOT NULL REFERENCES results.tool_run (id),
            key        text NOT NULL CONSTRAINT insight_key CHECK (key ~ '{KEY}'),
            position   integer NOT NULL CONSTRAINT insight_position CHECK (position >= 0),
            tool_id    text NOT NULL,
            title      text NOT NULL CONSTRAINT insight_title CHECK (length(title) BETWEEN 1 AND 200),
            summary    text CONSTRAINT insight_summary CHECK (length(summary) <= 500),
            importance text NOT NULL CONSTRAINT insight_importance CHECK (importance IN ('low', 'medium', 'high', 'critical')),
            body       jsonb NOT NULL CONSTRAINT insight_body CHECK (jsonb_typeof(body) = 'object'),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT insight_once UNIQUE (run_id, key)
        )
        """
    )
    op.execute("CREATE INDEX insight_latest ON results.insight (created_at DESC)")
    op.execute(
        f"""
        CREATE TABLE results.artifact (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id     text NOT NULL REFERENCES results.tool_run (id),
            key        text NOT NULL CONSTRAINT artifact_key CHECK (key ~ '{KEY}'),
            kind       text NOT NULL CONSTRAINT artifact_kind CHECK (kind IN ('parquet', 'csv', 'json', 'model_card')),
            file       text NOT NULL CONSTRAINT artifact_file
                           CHECK (file ~ '^[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}}$' AND position('..' IN file) = 0),
            title      text CONSTRAINT artifact_title CHECK (length(title) <= 200),
            bytes      bigint CONSTRAINT artifact_bytes CHECK (bytes >= 0),
            sha256     text CONSTRAINT artifact_sha256 CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
            object_key text,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT artifact_once UNIQUE (run_id, key)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE results.action_proposal (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id           text NOT NULL REFERENCES results.tool_run (id),
            key              text NOT NULL CONSTRAINT proposal_key CHECK (key ~ '{KEY}'),
            tool_id          text NOT NULL,
            title            text NOT NULL CONSTRAINT proposal_title CHECK (length(title) BETWEEN 1 AND 200),
            governance_level smallint NOT NULL CONSTRAINT proposal_level CHECK (governance_level BETWEEN 0 AND 4),
            body             jsonb NOT NULL CONSTRAINT proposal_body CHECK (jsonb_typeof(body) = 'object'),
            status           text NOT NULL DEFAULT 'open'
                CONSTRAINT proposal_status CHECK (status IN ('open', 'approved', 'rejected', 'expired')),
            created_at       timestamptz NOT NULL DEFAULT now(),
            decided_at       timestamptz,
            CONSTRAINT proposal_once UNIQUE (run_id, key)
        )
        """
    )
    op.execute(
        "CREATE INDEX proposal_open ON results.action_proposal (created_at DESC) WHERE status = 'open'"
    )
    op.execute(
        """
        CREATE TABLE results.action_decision (
            id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            proposal_id uuid NOT NULL REFERENCES results.action_proposal (id),
            decided_by  text NOT NULL CONSTRAINT decision_by CHECK (length(decided_by) BETWEEN 1 AND 128),
            decision    text NOT NULL CONSTRAINT decision_kind CHECK (decision IN ('approve', 'reject', 'comment')),
            comment     text CONSTRAINT decision_comment CHECK (length(comment) <= 2000),
            decided_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX decision_by_proposal ON results.action_decision (proposal_id, decided_at)")
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON results.action_decision FROM %I',
                           current_database() || '_rw');
        END $$;
        """
    )


def downgrade() -> None:
    for table in ("action_decision", "action_proposal", "artifact", "insight", "tool_run"):
        op.execute(f"DROP TABLE IF EXISTS results.{table}")
