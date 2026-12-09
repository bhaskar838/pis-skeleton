"""Mapping Spec versions keep their dry run (P2-T7b, ADR-0062).

* ``auto_acceptable``  the mapping worker's decision: the version may be accepted without a person once its dry run
                       passes (τ_auto met, nothing forcing review). It is written with the version and never changes.
* ``dry_run``          the summary of the latest dry run (``dcs_transform.DryRun.summary``: counts, names and
                       results, no cell values), written by the transform worker.

The immutability trigger now also keeps ``auto_acceptable``.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

TRIGGER = """
CREATE OR REPLACE FUNCTION mapping.keep_spec_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.id, NEW.dataset_id, NEW.version, NEW.target_entity, NEW.cbm_version, NEW.proposed_by,
        NEW.created_at, NEW.spec - 'status' - 'provenance'{new})
       IS DISTINCT FROM
       (OLD.id, OLD.dataset_id, OLD.version, OLD.target_entity, OLD.cbm_version, OLD.proposed_by,
        OLD.created_at, OLD.spec - 'status' - 'provenance'{old}) THEN
        RAISE EXCEPTION 'a mapping spec version is immutable: write a new version';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
           (OLD.status = 'DRAFT' AND NEW.status IN ('AUTO_ACCEPTED', 'ACCEPTED', 'REJECTED', 'SUPERSEDED'))
        OR (OLD.status = 'AUTO_ACCEPTED' AND NEW.status IN ('ACCEPTED', 'REJECTED', 'SUPERSEDED'))
        OR (OLD.status = 'ACCEPTED' AND NEW.status = 'SUPERSEDED')) THEN
        RAISE EXCEPTION 'a mapping spec cannot go from % to %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END $$
"""


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE mapping.mapping_spec
            ADD COLUMN auto_acceptable boolean NOT NULL DEFAULT false,
            ADD COLUMN dry_run jsonb CONSTRAINT mapping_spec_dry_run_object
                CHECK (dry_run IS NULL OR jsonb_typeof(dry_run) = 'object')
        """
    )
    op.execute(TRIGGER.format(new=", NEW.auto_acceptable", old=", OLD.auto_acceptable"))


def downgrade() -> None:
    op.execute(TRIGGER.format(new="", old=""))
    op.execute("ALTER TABLE mapping.mapping_spec DROP COLUMN dry_run, DROP COLUMN auto_acceptable")
