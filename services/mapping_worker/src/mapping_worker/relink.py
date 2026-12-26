"""What a person's decision about a table does to the tables that refer to it (ADR-0193).

An order's mapping is often accepted before a person has said what the ``customers`` or ``users`` table holds, so its
customer is still empty, or named after what the draft took that table for. ``relink`` runs in the transaction that
accepts a version. For each live mapping of the same source with a foreign key to the accepted version's table:

* one that DCS accepted by itself gets a next version whose references follow the decision (``links.relinked``), in the
  place of the old one: only references change, each one the source declares. What a person accepted stays as it is;
* where references changed, or what they name is made otherwise than before (``dcs_transform.links.holds``), its rows
  have to be loaded again: the answer is the first batch that holds such a table, and the workflow rebuilds core from
  there (ADR-0068). The batch is kept in the audit event, so that a retried activity gives the same answer.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import asyncpg

from dcs_cbm import CBM_VERSION
from dcs_cbm.model import EntityDef
from dcs_contracts.mapping_spec import LIVE, mapping_spec_errors
from dcs_transform import carry
from dcs_transform import links as made
from mapping_worker import links, spec, store
from mapping_worker.facts import Dataset

ACTION = "mapping.references_followed"  # details: the batch to rebuild from and the versions written
PROPOSER = "rules:links@1"


@dataclass(frozen=True)
class Written:
    spec_id: str
    dataset_id: str
    version: int


@dataclass(frozen=True)
class Followed:
    batch_id: str = ""  # the first batch to load again; "" when nothing else changes
    written: tuple[Written, ...] = ()


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def _doc(conn: asyncpg.Connection, spec_id: uuid.UUID) -> dict[str, Any]:
    found: dict[str, Any] = _json(
        await conn.fetchval("SELECT spec FROM mapping.mapping_spec WHERE id = $1", spec_id)
    )
    return found


async def before(conn: asyncpg.Connection, spec_id: uuid.UUID) -> Followed:
    """What an earlier attempt of the same decision answered."""
    details = _json(
        await conn.fetchval(
            "SELECT details FROM audit_local.event WHERE action = $1 AND target_id = $2 ORDER BY id DESC LIMIT 1",
            ACTION,
            str(spec_id),
        )
    )
    return Followed(details["batch_id"]) if details else Followed()


async def relink(
    conn: asyncpg.Connection,
    spec_id: uuid.UUID,
    replaced: str,
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
    *,
    tenant_id: str,
    user_id: uuid.UUID,
) -> Followed:
    """After ``spec_id`` was accepted in the place of ``replaced`` (a spec ID, or "")."""
    me = await conn.fetchrow(
        "SELECT d.source_id, d.stream, d.batch_id, b.extracted_at FROM mapping.mapping_spec s "
        "JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id WHERE s.id = $1",
        spec_id,
    )
    stream = me["stream"]
    # two decisions of one source may both be about a table's parents: the second starts from the first's versions
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('dcs-relink:' || $1, 0))", me["source_id"]
    )
    rows = await conn.fetch(
        "SELECT s.id, s.dataset_id, s.status, s.spec, d.batch_id, b.extracted_at FROM mapping.mapping_spec s "
        "JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE d.source_id = $1 AND d.stream <> $2 AND s.status = ANY($3::text[]) AND s.carried_from IS NULL "
        "AND b.status = 'committed' AND (strpos(s.spec::text, 'ref_of(') > 0 OR EXISTS (SELECT 1 "
        "FROM jsonb_array_elements(b.manifest -> 'streams') AS e(entry), "
        "jsonb_array_elements(coalesce(e.entry -> 'foreign_keys', '[]'::jsonb)) AS f(key) "
        "WHERE e.entry ->> 'stream' = d.stream AND f.key ->> 'stream' = $2)) ORDER BY d.stream, d.id",
        me["source_id"],
        stream,
        list(LIVE),
    )
    old = made.parent_spec(await _doc(conn, uuid.UUID(replaced)), entities) if replaced else None
    new = made.parent_spec(await _doc(conn, spec_id), entities)
    changed, written = [], []
    for row in rows:
        doc = _json(row["spec"])
        moved = made.holds(doc, stream, old) != made.holds(doc, stream, new)
        if row["status"] == store.AUTO_ACCEPTED:
            version = await _next(conn, row, doc, stream, entities, dictionary, tenant_id, spec_id, user_id)
            if version is not None:
                written.append(version)
                moved = True
        if moved:
            changed.append((row["extracted_at"], str(row["batch_id"])))
    if not changed:
        return Followed()
    batch = min([*changed, (me["extracted_at"], str(me["batch_id"]))])[1]
    details = {"batch_id": batch, "tables": len(changed), "versions": [w.spec_id for w in written]}
    await store.audit(conn, ACTION, spec_id, details, user_id=user_id)
    return Followed(batch, tuple(written))


async def _next(
    conn: asyncpg.Connection,
    row: Any,
    doc: dict[str, Any],
    stream: str,
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
    tenant_id: str,
    decided: uuid.UUID,
    user_id: uuid.UUID,
) -> Written | None:
    """The mapping's next version, its references to ``stream`` as the decision made them, live in its place; None
    when they are so already."""
    data = await store.dataset(conn, row["dataset_id"])
    if data is None:  # pragma: no cover - a dataset with a version was profiled
        return None
    found = await store.parents(conn, data.source_id, [k.stream for k in data.foreign])
    data = replace(data, links=links.resolved(data, found, entities)[0])
    new = links.relinked(doc, data, stream, entities)
    if new is None:
        return None
    version = 1 + await conn.fetchval(
        "SELECT max(version) FROM mapping.mapping_spec WHERE dataset_id = $1", row["dataset_id"]
    )
    new |= {"version": version, "status": store.AUTO_ACCEPTED, "provenance": {"proposer": PROPOSER}}
    if mapping_spec_errors(new, dict(dictionary)) or _refused(new, data, tenant_id, entities, dictionary):
        return None
    new_id = uuid.uuid4()
    await store.supersede(conn, row["dataset_id"], new_id, user_id)
    await conn.execute(
        "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
        "proposed_by, auto_acceptable, decided_at, decided_by) "
        "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, true, now(), $9)",
        new_id,
        row["dataset_id"],
        version,
        store.AUTO_ACCEPTED,
        new["target_entity"],
        json.dumps(new, ensure_ascii=False),
        CBM_VERSION,
        PROPOSER,
        store.ACTOR,
    )
    details = {"dataset_id": str(row["dataset_id"]), "version": version, "after": str(decided)}
    await store.audit(conn, store.ACCEPTED_ACTION, new_id, details)
    await carry.follow(conn, row["id"], new_id, actor=store.ACTOR, now=datetime.now(UTC))
    return Written(str(new_id), str(row["dataset_id"]), version)


def _refused(
    doc: Mapping[str, Any],
    data: Dataset,
    tenant_id: str,
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
) -> bool:
    return bool(spec.dry_run(doc, data, tenant_id=tenant_id, entities=entities, dictionary=dictionary))
