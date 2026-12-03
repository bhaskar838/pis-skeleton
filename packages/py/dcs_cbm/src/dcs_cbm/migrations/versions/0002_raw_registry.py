"""Raw registry (SPEC §11.2, Phase 1 plan P1-T11a): ingestion batches, raw datasets, profiles, review items.

* ``ingestion_batch``  one row per Ingestion Manifest (ADR-0017); the manifest is stored as received.
* ``raw_dataset``      one row per manifest stream (for files: per extracted table), pointing at its Bronze prefix.
* ``dataset_profile`` / ``column_profile``  the basic profile (row count, columns, inferred types; P1-T11b).
* ``review_item``      things a person must look at (ambiguous headers, parser warnings, ...).

Raw is immutable (SPEC §2 P3): a batch's manifest and a dataset's description cannot be changed once registered
(triggers below), and the worker role cannot delete either. Only status columns move. Retention purges are decided
later (OPEN_QUESTIONS Q7) and will run as the owner role.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = ("review_item", "column_profile", "dataset_profile", "raw_dataset", "ingestion_batch")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE raw_registry.ingestion_batch (
            id               uuid PRIMARY KEY,
            source_id        text NOT NULL,
            channel          text NOT NULL,
            manifest_version text NOT NULL,
            manifest         jsonb NOT NULL,
            manifest_uri     text NOT NULL,
            checksums        jsonb NOT NULL DEFAULT '{}'::jsonb,
            status           text NOT NULL DEFAULT 'registered'
                             CHECK (status IN ('registered', 'committed', 'failed')),
            extracted_at     timestamptz NOT NULL,
            registered_at    timestamptz NOT NULL DEFAULT now(),
            committed_at     timestamptz
        )
        """
    )
    op.execute(
        "CREATE INDEX ingestion_batch_source_idx ON raw_registry.ingestion_batch (source_id, extracted_at DESC)"
    )
    op.execute(
        """
        CREATE TABLE raw_registry.raw_dataset (
            id              uuid PRIMARY KEY,
            batch_id        uuid NOT NULL REFERENCES raw_registry.ingestion_batch (id),
            source_id       text NOT NULL,
            stream          text NOT NULL,
            name            text NOT NULL,
            source_locator  jsonb NOT NULL DEFAULT '{}'::jsonb,
            bronze_uri      text NOT NULL,
            schema_snapshot jsonb NOT NULL,
            schema_hash     text NOT NULL,
            row_count       bigint NOT NULL CHECK (row_count >= 0),
            status          text NOT NULL DEFAULT 'registered'
                            CHECK (status IN ('registered', 'profiled', 'archived')),
            created_at      timestamptz NOT NULL DEFAULT now(),
            UNIQUE (batch_id, stream)
        )
        """
    )
    op.execute("CREATE INDEX raw_dataset_source_idx ON raw_registry.raw_dataset (source_id, created_at DESC)")
    op.execute("CREATE INDEX raw_dataset_created_idx ON raw_registry.raw_dataset (created_at DESC, id DESC)")
    op.execute(
        """
        CREATE TABLE raw_registry.dataset_profile (
            dataset_id       uuid PRIMARY KEY REFERENCES raw_registry.raw_dataset (id) ON DELETE CASCADE,
            row_count        bigint NOT NULL CHECK (row_count >= 0),
            column_count     integer NOT NULL CHECK (column_count >= 0),
            profiler_version text NOT NULL,
            profile          jsonb NOT NULL DEFAULT '{}'::jsonb,
            profiled_at      timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE raw_registry.column_profile (
            dataset_id     uuid NOT NULL REFERENCES raw_registry.raw_dataset (id) ON DELETE CASCADE,
            ordinal        integer NOT NULL CHECK (ordinal >= 1),
            name           text NOT NULL,
            original_name  text,
            inferred_type  text NOT NULL,
            null_count     bigint NOT NULL DEFAULT 0 CHECK (null_count >= 0),
            distinct_count bigint CHECK (distinct_count >= 0),
            stats          jsonb NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY (dataset_id, ordinal)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE raw_registry.review_item (
            id          uuid PRIMARY KEY,
            batch_id    uuid REFERENCES raw_registry.ingestion_batch (id),
            dataset_id  uuid REFERENCES raw_registry.raw_dataset (id) ON DELETE CASCADE,
            kind        text NOT NULL,
            status      text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'dismissed')),
            payload     jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at  timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            resolved_by uuid,
            CHECK (batch_id IS NOT NULL OR dataset_id IS NOT NULL)
        )
        """
    )
    op.execute(
        "CREATE INDEX review_item_open_idx ON raw_registry.review_item (created_at DESC) WHERE status = 'open'"
    )

    # Raw is immutable: only the status columns of a registered batch or dataset may change.
    op.execute(
        """
        CREATE FUNCTION raw_registry.keep_batch_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (NEW.id, NEW.source_id, NEW.channel, NEW.manifest_version, NEW.manifest, NEW.manifest_uri,
                NEW.checksums, NEW.extracted_at, NEW.registered_at)
               IS DISTINCT FROM
               (OLD.id, OLD.source_id, OLD.channel, OLD.manifest_version, OLD.manifest, OLD.manifest_uri,
                OLD.checksums, OLD.extracted_at, OLD.registered_at) THEN
                RAISE EXCEPTION 'a registered ingestion batch is immutable';
            END IF;
            RETURN NEW;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER ingestion_batch_immutable BEFORE UPDATE ON raw_registry.ingestion_batch "
        "FOR EACH ROW EXECUTE FUNCTION raw_registry.keep_batch_immutable()"
    )
    op.execute(
        """
        CREATE FUNCTION raw_registry.keep_dataset_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (NEW.id, NEW.batch_id, NEW.source_id, NEW.stream, NEW.name, NEW.source_locator, NEW.bronze_uri,
                NEW.schema_snapshot, NEW.schema_hash, NEW.row_count, NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.batch_id, OLD.source_id, OLD.stream, OLD.name, OLD.source_locator, OLD.bronze_uri,
                OLD.schema_snapshot, OLD.schema_hash, OLD.row_count, OLD.created_at) THEN
                RAISE EXCEPTION 'a registered raw dataset is immutable';
            END IF;
            RETURN NEW;
        END $$
        """
    )
    op.execute(
        "CREATE TRIGGER raw_dataset_immutable BEFORE UPDATE ON raw_registry.raw_dataset "
        "FOR EACH ROW EXECUTE FUNCTION raw_registry.keep_dataset_immutable()"
    )
    # Default privileges (0001) gave the worker role DML on these tables; batches and datasets are never deleted
    # by it.
    op.execute(
        """
        DO $$
        DECLARE db text := current_database();
        BEGIN
            EXECUTE format('REVOKE DELETE, TRUNCATE ON raw_registry.ingestion_batch FROM %I', db || '_rw');
            EXECUTE format('REVOKE DELETE, TRUNCATE ON raw_registry.raw_dataset FROM %I', db || '_rw');
        END $$;
        """
    )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TABLE IF EXISTS raw_registry.{table}")
    op.execute("DROP FUNCTION IF EXISTS raw_registry.keep_dataset_immutable()")
    op.execute("DROP FUNCTION IF EXISTS raw_registry.keep_batch_immutable()")
