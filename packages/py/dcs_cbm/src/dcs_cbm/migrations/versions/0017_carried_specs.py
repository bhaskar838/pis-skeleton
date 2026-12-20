"""A stream's later batches keep its mapping (P4-T7a2, plan D9, ADR-0120).

* ``carried_from``  the live version this one copies for a later batch of the same stream; the mapping worker
                    writes it with the version, and it never changes. A carried version is its dataset's version
                    like any other: dry-run, accepted without a person once the dry run passes, loaded, replayed. The
                    TPS leaves it out, as it computes what the version it copies computes; when a person or a
                    restore replaces that version, the carried ones are carried again from the one that replaces it.

The Mapping Spec document cannot say so (its ``provenance`` keeps to the contract: the copied version's proposer), so
the column does. The immutability trigger now also keeps ``carried_from``.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

TRIGGER = """
CREATE OR REPLACE FUNCTION mapping.keep_spec_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.id, NEW.dataset_id, NEW.version, NEW.target_entity, NEW.cbm_version, NEW.proposed_by,
        NEW.created_at, NEW.spec - 'status' - 'provenance', NEW.auto_acceptable{new})
       IS DISTINCT FROM
       (OLD.id, OLD.dataset_id, OLD.version, OLD.target_entity, OLD.cbm_version, OLD.proposed_by,
        OLD.created_at, OLD.spec - 'status' - 'provenance', OLD.auto_acceptable{old}) THEN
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
            ADD COLUMN carried_from uuid REFERENCES mapping.mapping_spec (id),
            ADD CONSTRAINT mapping_spec_not_carried_from_itself CHECK (carried_from IS DISTINCT FROM id)
        """
    )
    op.execute(
        "CREATE INDEX mapping_spec_carried_from ON mapping.mapping_spec (carried_from) WHERE carried_from IS NOT NULL"
    )
    op.execute(TRIGGER.format(new=", NEW.carried_from", old=", OLD.carried_from"))


def downgrade() -> None:
    op.execute(TRIGGER.format(new="", old=""))
    op.execute("DROP INDEX IF EXISTS mapping.mapping_spec_carried_from")
    op.execute(
        "ALTER TABLE mapping.mapping_spec DROP CONSTRAINT mapping_spec_not_carried_from_itself, "
        "DROP COLUMN carried_from"
    )
