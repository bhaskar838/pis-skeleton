"""Carried versions (P4-T7a2, plan D9, ADR-0120; a database's tables, ADR-0155; a paired machine's, ADR-0163): a
stream's later batches keep its mapping.

An API source's streams, a database source's tables and what the Bridge reads get a new dataset with every sync. A
stream's first dataset is mapped as any dataset is (a template, the rules, the model, a person); each later one gets a
copy of the stream's mapping, ``carried_from`` it, when the copy can load it: the dataset has every column the mapping
needs (``needs``).
A column that only optional fields read may be missing (an API batch's Bronze has only the fields its records hold): a
carried version compiles ``sparse`` and reads it as null.

* ``root``: the version a dataset may carry: the newest live version that is not itself carried, among the datasets
  of the same source and stream from batches extracted no later than its own. ``rekeyed``: the source has since said
  that other columns tell the stream's rows apart; core's IDs are made from the old ones, which may now be the same
  for two rows, so the version is not carried and a person decides.
* ``needs``: the columns a version cannot do without: its source key's, its unpivot's and its target's required
  fields'.
* ``document``: a version's document, copied for another dataset.
* ``carry``: a carried version, accepted without a person (a replacement or a restore carries again; a new
  dataset's copy is the mapping worker's draft, dry-run first).
* ``follow``: in the transaction that replaces a version (a person's decision, a restore) or takes it out (a
  restore), each live version carried from it is superseded and carried again from its replacement, or from its
  stream's root when there is none.

The TPS leaves carried versions out (``tps.live``): they compute what the version they copy computes, so a sync's
later batches do not change it. Replays load them, as they load every live version.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from dcs_cbm.model import EntityDef
from dcs_contracts.mapping_spec import LIVE
from dcs_dsl import DslError, parse
from dcs_transform.compiler import columns_in, made_columns

AUTO_ACCEPTED = "AUTO_ACCEPTED"
STREAMED = ("API", "BRIDGE", "DATABASE")  # channels whose streams come again with every sync
CARRIED_ACTION = "mapping.spec_carried"  # details: the dataset, the version and the version it copies


@dataclass(frozen=True)
class Root:
    spec_id: uuid.UUID
    dataset_id: uuid.UUID
    document: dict[str, Any]
    target_entity: str
    cbm_version: str
    proposed_by: str
    rekeyed: bool = False


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def needs(doc: Mapping[str, Any], entities: Mapping[str, EntityDef]) -> set[str]:
    """The columns a valid version cannot do without: its source key's, its unpivot's, and those of the required
    fields of its target and of each child it writes (an expression that does not parse needs nothing: the dry run
    refuses it)."""

    def required(entity: str, fields: Mapping[str, Any]) -> list[str]:
        found = entities.get(entity)
        names = {f.name for f in found.fields if f.spec.required} if found is not None else set()
        return [item["expr"] for name, item in fields.items() if name in names]

    texts = [doc["source_pk"], *required(doc["target_entity"], doc["fields"])]
    for child, mapping in (doc.get("child_mappings") or {}).items():
        texts.extend(required(child, mapping["fields"]))
    found: set[str] = set()
    for text in texts:
        try:
            found.update(columns_in(parse(text)))
        except DslError:
            continue
    return (found - made_columns(doc)) | set((doc.get("unpivot") or {}).get("columns", []))


def document(root: Mapping[str, Any], dataset_id: uuid.UUID, version: int, status: str) -> dict[str, Any]:
    """``root``'s document as version ``version`` of another dataset. Its proposer stays the root's: the Mapping Spec
    contract has no word for a copy, so ``mapping_spec.carried_from`` says it."""
    return {
        **root,
        "dataset_id": str(dataset_id),
        "version": version,
        "status": status,
        "provenance": {"proposer": root["provenance"]["proposer"]},
    }


# A paired machine may also send files as they are. A table of one has its place in the file for a name (``t001_data``),
# and the next file's may be another table altogether.
_NAMED = "(me.channel <> 'BRIDGE' OR me.stream !~ '^t[0-9]{3,}(_|$)')"

# The key the batch's manifest gives the dataset's stream; null when it gives none (a child table's, a file's).
_KEY = (
    "(SELECT e.entry -> 'primary_key' FROM jsonb_array_elements(b.manifest -> 'streams') AS e(entry) "
    "WHERE e.entry ->> 'stream' = d.stream LIMIT 1)"
)


async def root(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> Root | None:
    """The version ``dataset_id`` may carry, or None (a file's dataset, a stream's first, or none of its stream's
    earlier datasets has a live version that is not carried)."""
    row = await conn.fetchrow(
        f"WITH me AS (SELECT d.source_id, d.stream, b.extracted_at, b.channel, {_KEY} AS key "
        "FROM raw_registry.raw_dataset d "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id WHERE d.id = $1) "
        "SELECT s.id, s.dataset_id, s.spec, s.target_entity, s.cbm_version, s.proposed_by, "
        f"me.key <> {_KEY} AS rekeyed "
        "FROM me, mapping.mapping_spec s "
        "JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        f"WHERE me.channel = ANY($3::text[]) AND {_NAMED} "
        "AND d.source_id = me.source_id AND d.stream = me.stream AND d.id <> $1 "
        "AND b.channel = me.channel "
        "AND b.status = 'committed' AND b.extracted_at <= me.extracted_at "
        "AND s.status = ANY($2::text[]) AND s.carried_from IS NULL "
        "ORDER BY b.extracted_at DESC, b.id DESC, d.id DESC LIMIT 1",
        dataset_id,
        list(LIVE),
        list(STREAMED),
    )
    if row is None:
        return None
    return Root(
        row["id"],
        row["dataset_id"],
        _json(row["spec"]),
        row["target_entity"],
        row["cbm_version"],
        row["proposed_by"],
        rekeyed=row["rekeyed"] is True,  # null: one of the two has no key to compare
    )


async def _version(conn: asyncpg.Connection, spec_id: uuid.UUID) -> Root:
    row = await conn.fetchrow(
        "SELECT id, dataset_id, spec, target_entity, cbm_version, proposed_by FROM mapping.mapping_spec WHERE id = $1",
        spec_id,
    )
    if (
        row is None
    ):  # pragma: no cover - the caller read it in this transaction, and versions are never deleted
        raise LookupError(f"no mapping spec {spec_id}")
    return Root(
        row["id"],
        row["dataset_id"],
        _json(row["spec"]),
        row["target_entity"],
        row["cbm_version"],
        row["proposed_by"],
    )


async def carry(
    conn: asyncpg.Connection, root_id: uuid.UUID, dataset_id: uuid.UUID, *, actor: str, now: datetime
) -> uuid.UUID:
    """A new live version of ``dataset_id`` carried from ``root_id``, with its audit event; the dataset has no live
    version (the caller superseded it)."""
    found = await _version(conn, root_id)
    number = await conn.fetchval(
        "SELECT coalesce(max(version), 0) + 1 FROM mapping.mapping_spec WHERE dataset_id = $1", dataset_id
    )
    doc = document(found.document, dataset_id, number, AUTO_ACCEPTED)
    new_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
        "proposed_by, auto_acceptable, carried_from, decided_at, decided_by) "
        "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, true, $9, $10, $11)",
        new_id,
        dataset_id,
        number,
        AUTO_ACCEPTED,
        found.target_entity,
        json.dumps(doc, ensure_ascii=False),
        found.cbm_version,
        found.proposed_by,
        root_id,
        now,
        actor,
    )
    await audit(
        conn, new_id, actor, {"dataset_id": str(dataset_id), "version": number, "carried_from": str(root_id)}
    )
    return new_id


async def audit(conn: asyncpg.Connection, spec_id: uuid.UUID, actor: str, details: dict[str, Any]) -> None:
    kind, ident = ("user", actor.removeprefix("user:")) if actor.startswith("user:") else ("system", actor)
    await conn.execute(
        "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
        "VALUES ($1, $2, $3, 'mapping_spec', $4, $5::jsonb)",
        kind,
        ident,
        CARRIED_ACTION,
        str(spec_id),
        json.dumps(details, ensure_ascii=False),
    )


async def again(
    conn: asyncpg.Connection, dataset_id: uuid.UUID, *, actor: str, now: datetime
) -> uuid.UUID | None:
    """``dataset_id``, without a live version, carried from its stream's root, if it has one with its key."""
    found = await root(conn, dataset_id)
    if found is None or found.rekeyed:
        return None
    return await carry(conn, found.spec_id, dataset_id, actor=actor, now=now)


async def follow(
    conn: asyncpg.Connection, old: uuid.UUID, new: uuid.UUID | None, *, actor: str, now: datetime
) -> tuple[uuid.UUID, ...]:
    """The live versions carried from ``old``, superseded and carried again from ``new`` (``old``'s replacement)
    or, without one, from their stream's root; the versions written. Call it in the transaction that replaced or
    took out ``old``, after it did."""
    rows = await conn.fetch(
        "SELECT id, dataset_id FROM mapping.mapping_spec WHERE carried_from = $1 AND status = ANY($2::text[]) "
        "ORDER BY dataset_id",
        old,
        list(LIVE),
    )
    written: list[uuid.UUID] = []
    for r in rows:
        await conn.execute(
            "UPDATE mapping.mapping_spec SET status = 'SUPERSEDED', "
            "spec = jsonb_set(spec, '{status}', '\"SUPERSEDED\"') WHERE id = $1",
            r["id"],
        )
        if new is not None:
            written.append(await carry(conn, new, r["dataset_id"], actor=actor, now=now))
        elif (found := await again(conn, r["dataset_id"], actor=actor, now=now)) is not None:
            written.append(found)
    return tuple(written)
