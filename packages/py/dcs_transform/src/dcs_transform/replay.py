"""Rebuild the tenant's core from Bronze with a TPS version (SPEC §6.5 "Replay"; ADR-0068).

The transform worker's ``ReplayWorkflow(tps_version, from_batch)`` runs one activity, and the activity runs the whole
replay in one transaction of the tenant DB, so core shows the build before or the build after, never half of one:

1. ``begin``: the replay lock (each load takes it shared, so no load runs meanwhile), then the TPS: the version asked
   for is restored (``tps.restore``, nothing to do when the live mappings are its own already), or without one the
   live mappings are recorded (``tps.record``, nothing to do unless a spec changed outside the mapping worker).
2. The plan: the datasets of the TPS whose batch is committed and was extracted at or after ``from_batch`` (every
   batch, without it), in the order of their batches' ``extracted_at``, then batch and dataset ID.
3. ``rewind``: the core rows of every batch extracted from then on are deleted, with their quarantine rows not yet
   released, and a dimension's version that such a row had closed is current again. Core is then what the earlier
   batches built.
4. The caller loads the planned datasets with ``prepare`` and ``load``, in that order, in the same transaction, and
   ``finish`` writes the audit event.

Rows of a batch from then on whose dataset the TPS does not hold (its spec was superseded by a restore) are not
written again: that is the point. A fact row that an earlier batch also wrote is deleted with the later batch's rows
and comes back only if a replayed dataset still produces it: a replay from the first batch rebuilds everything.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import asyncpg

from dcs_cbm import CBM_VERSION
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef, qi
from dcs_cbm.tps import Tps
from dcs_transform import tps as tps_versions
from dcs_transform.compiler import TransformError
from dcs_transform.loader import REPLAY_LOCK, LoadResult

AUDIT_ACTION = "core.replayed"


@dataclass(frozen=True)
class Planned:
    dataset_id: uuid.UUID
    spec_id: uuid.UUID
    batch_id: uuid.UUID
    extracted_at: datetime


@dataclass(frozen=True)
class Begun:
    tps: Tps  # the current version, which the replay builds
    restored: str | None  # the version asked for, when its mappings had to be made live again
    since: datetime | None  # ``from_batch``'s extracted_at; None: every batch
    plan: tuple[Planned, ...]
    rewound: int  # core rows deleted


async def begin(
    conn: asyncpg.Connection,
    *,
    actor: str,
    version: str | None = None,
    from_batch: uuid.UUID | None = None,
    entities: Sequence[EntityDef] | None = None,
    cbm_version: str = CBM_VERSION,
) -> Begun:
    """Lock, settle the TPS, plan and rewind; call it inside the replay's transaction. ``TransformError`` when the
    version or the batch does not exist."""
    if not conn.is_in_transaction():
        raise TransformError(["a replay runs in one transaction: begin it first"])
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", REPLAY_LOCK)
    since = await _since(conn, from_batch)
    restored: str | None = None
    if version is not None:
        done = await tps_versions.restore(conn, version, actor=actor, cbm_version=cbm_version)
        tps, restored = done.tps, version if done.changed else None
    else:
        tps = (await tps_versions.record(conn, reason="replay", actor=actor, cbm_version=cbm_version)).tps
    plan = await _plan(conn, since)
    rewound = await rewind(conn, since, entities if entities is not None else CBM.entities)
    return Begun(tps, restored, since, plan, rewound)


async def _since(conn: asyncpg.Connection, from_batch: uuid.UUID | None) -> datetime | None:
    if from_batch is None:
        return None
    since: datetime | None = await conn.fetchval(
        "SELECT extracted_at FROM raw_registry.ingestion_batch WHERE id = $1", from_batch
    )
    if since is None:
        raise TransformError(["no such batch"])
    return since


async def _plan(conn: asyncpg.Connection, since: datetime | None) -> tuple[Planned, ...]:
    rows = await conn.fetch(
        "SELECT s.dataset_id, s.id AS spec_id, d.batch_id, b.extracted_at FROM mapping.mapping_spec s "
        "JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE s.status = ANY($1::text[]) AND b.status = 'committed' "
        "AND ($2::timestamptz IS NULL OR b.extracted_at >= $2) ORDER BY b.extracted_at, b.id, d.id",
        list(tps_versions.LIVE),
        since,
    )
    return tuple(Planned(r["dataset_id"], r["spec_id"], r["batch_id"], r["extracted_at"]) for r in rows)


def _count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])


async def rewind(conn: asyncpg.Connection, since: datetime | None, entities: Sequence[EntityDef]) -> int:
    """Delete what the batches extracted at or after ``since`` (all, with None) wrote into core, and the quarantine
    rows of theirs not yet released; a dimension's latest earlier version becomes current again. The core rows
    deleted."""
    later = "EXISTS (SELECT 1 FROM raw_registry.ingestion_batch b WHERE b.id = {t}.batch_id AND b.extracted_at >= $1)"
    deleted = 0
    for entity in entities:
        table = qi(entity.table)
        if since is None:
            deleted += _count(await conn.execute(f"DELETE FROM core.{table}"))
            await conn.execute(f"DELETE FROM core_quarantine.{table} WHERE released_at IS NULL")
            continue
        deleted += _count(
            await conn.execute(f"DELETE FROM core.{table} c WHERE {later.format(t='c')}", since)
        )
        await conn.execute(
            f"DELETE FROM core_quarantine.{table} q WHERE q.released_at IS NULL AND {later.format(t='q')}",
            since,
        )
        if entity.is_dimension:
            await conn.execute(
                f"UPDATE core.{table} c SET valid_to = NULL, is_current = true WHERE NOT c.is_current "
                f"AND NOT EXISTS (SELECT 1 FROM core.{table} n WHERE n.id = c.id "
                "AND (n.is_current OR n.valid_from > c.valid_from))"
            )
    return deleted


async def finish(conn: asyncpg.Connection, begun: Begun, loaded: Sequence[LoadResult], *, actor: str) -> None:
    """The replay's audit event (each load wrote its own)."""
    kind, ident = ("user", actor.removeprefix("user:")) if actor.startswith("user:") else ("system", actor)
    totals: dict[str, Mapping[str, int]] = {}
    for result in loaded:
        for e in result.entities:
            seen = totals.get(e.entity, {})
            totals[e.entity] = {
                "inserted": seen.get("inserted", 0) + e.inserted,
                "quarantined": seen.get("quarantined", 0) + e.quarantined,
            }
    await conn.execute(
        "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
        "VALUES ($1, $2, $3, 'tps_version', $4, $5::jsonb)",
        kind,
        ident,
        AUDIT_ACTION,
        begun.tps.tps_version,
        json.dumps(
            {
                "hash": begun.tps.hash,
                "restored": begun.restored,
                "since": begun.since.isoformat() if begun.since else None,
                "datasets": len(loaded),
                "rewound": begun.rewound,
                "entities": totals,
            }
        ),
    )
