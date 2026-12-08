"""Column signatures and inclusion dependencies (P2-T1b2, ADR-0054).

* ``column_signature``      per profiled column that may refer to a key: a sample of its distinct values' MD5 hashes;
                            for a single-column key also a Bloom filter of every distinct value's hash. No sensitive
                            column has one.
* ``inclusion_dependency``  a column whose sampled values a key's filter (nearly) all holds: a foreign key candidate,
                            with its containment score.

The read-only role (the data-api) reads the dependencies but not the signatures: hashes of customer values are the
profiler's working data, and no page needs them.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE raw_registry.column_signature (
            dataset_id        uuid NOT NULL REFERENCES raw_registry.raw_dataset (id) ON DELETE CASCADE,
            column_name       text NOT NULL,
            signature_version text NOT NULL,
            kind              text NOT NULL CHECK (kind IN ('integer', 'text')),
            header_words      text[] NOT NULL,
            distinct_count    bigint NOT NULL CHECK (distinct_count >= 0),
            sample            bytea NOT NULL CHECK (octet_length(sample) % 16 = 0),
            bloom             bytea,
            bloom_hashes      smallint,
            dense             boolean NOT NULL DEFAULT false,
            created_at        timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (dataset_id, column_name),
            CHECK ((bloom IS NULL) = (bloom_hashes IS NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX column_signature_keys ON raw_registry.column_signature (distinct_count) WHERE bloom IS NOT NULL"
    )
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format('REVOKE ALL ON raw_registry.column_signature FROM %I', current_database() || '_ro');
        END $$;
        """
    )
    op.execute(
        """
        CREATE TABLE raw_registry.inclusion_dependency (
            dependent_dataset_id  uuid NOT NULL REFERENCES raw_registry.raw_dataset (id) ON DELETE CASCADE,
            dependent_column      text NOT NULL,
            referenced_dataset_id uuid NOT NULL REFERENCES raw_registry.raw_dataset (id) ON DELETE CASCADE,
            referenced_column     text NOT NULL,
            containment           real NOT NULL CHECK (containment > 0 AND containment <= 1),
            sampled               integer NOT NULL CHECK (sampled > 0),
            found_at              timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (dependent_dataset_id, dependent_column, referenced_dataset_id, referenced_column)
        )
        """
    )
    op.execute(
        "CREATE INDEX inclusion_dependency_referenced ON raw_registry.inclusion_dependency (referenced_dataset_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE raw_registry.inclusion_dependency")
    op.execute("DROP TABLE raw_registry.column_signature")
