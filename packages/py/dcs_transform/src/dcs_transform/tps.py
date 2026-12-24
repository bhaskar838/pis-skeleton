"""Tenant Pipeline Spec versions in the tenant DB (``mapping.tps_version``; ADR-0068), as ``<tenant>_rw``.

* ``live``: the datasets the tenant's live Mapping Spec versions (``AUTO_ACCEPTED`` or ``ACCEPTED``) make now,
  carried versions left out: they compute what the version they copy computes (``dcs_transform.carry``, ADR-0120).
* ``current``: the current stored version, or None before the first; ``stored``: any stored version.
* ``record``: a new version when the live datasets are not the current version's (another spec version, a dataset
  more or less, another CBM version), made current, with its audit event; nothing otherwise. Call it in the
  transaction that changes a spec's status, so the TPS never lags behind the specs.
* ``restore``: an older version's mappings become live again. A dataset whose live version computes something else
  (another spec hash) gets a new ``ACCEPTED`` version, a copy of the one the older TPS names, accepted in the name
  of whoever restores, and its live version is superseded; a live dataset the older TPS does not hold has its live
  version superseded. The versions carried from a superseded one follow it (``carry.follow``), and the synced dataset
  of one that is not replaced is carried from its stream's root again, as it was before it had a mapping of its
  own. Then ``record``: the new TPS version has the older one's hash when the CBM is the same.

Nothing is deleted or changed in place: spec and TPS versions are immutable (tenant schema 0005), so a restore writes
forward. A transaction-scoped lock keeps two writers from racing for one version number.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg

from dcs_cbm import CBM_VERSION
from dcs_cbm.tps import Tps, TpsDataset, bump, document, spec_hash
from dcs_transform import carry
from dcs_transform.compiler import TransformError

LOCK = "mapping:tps"
LIVE = ("AUTO_ACCEPTED", "ACCEPTED")
RECORDED_ACTION = "mapping.tps_recorded"
RESTORED_ACTION = "mapping.tps_restored"


@dataclass(frozen=True)
class Recorded:
    tps: Tps
    created: bool  # False: the live datasets were the current version's already


@dataclass(frozen=True)
class Restored:
    tps: Tps  # the current version afterwards
    restored: str  # the version asked for
    superseded: tuple[uuid.UUID, ...]  # the live spec versions superseded
    written: tuple[uuid.UUID, ...]  # the new spec versions (copies of the ones the restored TPS names)

    @property
    def changed(self) -> bool:
        return bool(self.superseded or self.written)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _actor(actor: str) -> tuple[str, str]:
    """``user:<id>`` is a person; anything else names a system process."""
    return ("user", actor.removeprefix("user:")) if actor.startswith("user:") else ("system", actor)


async def _lock(conn: asyncpg.Connection) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", LOCK)


async def _audit(
    conn: asyncpg.Connection, action: str, actor: str, target: str, details: dict[str, Any]
) -> None:
    kind, ident = _actor(actor)
    await conn.execute(
        "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
        "VALUES ($1, $2, $3, 'tps_version', $4, $5::jsonb)",
        kind,
        ident,
        action,
        target,
        json.dumps(details, ensure_ascii=False),
    )


async def live(conn: asyncpg.Connection) -> tuple[TpsDataset, ...]:
    rows = await conn.fetch(
        "SELECT s.id, s.version, s.dataset_id, s.target_entity, s.spec, d.batch_id, d.source_id, d.stream "
        "FROM mapping.mapping_spec s JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "WHERE s.status = ANY($1::text[]) AND s.carried_from IS NULL ORDER BY s.dataset_id",
        list(LIVE),
    )
    return tuple(
        TpsDataset(
            dataset_id=r["dataset_id"],
            batch_id=r["batch_id"],
            source_id=r["source_id"],
            stream=r["stream"],
            target_entity=r["target_entity"],
            mapping_spec_id=r["id"],
            mapping_spec_version=r["version"],
            spec_hash=spec_hash(_json(r["spec"])),
        )
        for r in rows
    )


async def current(conn: asyncpg.Connection) -> Tps | None:
    raw = await conn.fetchval("SELECT tps FROM mapping.tps_version WHERE is_current")
    return None if raw is None else Tps.model_validate(_json(raw))


async def stored(conn: asyncpg.Connection, version: str) -> Tps | None:
    raw = await conn.fetchval("SELECT tps FROM mapping.tps_version WHERE version = $1", version)
    return None if raw is None else Tps.model_validate(_json(raw))


async def record(
    conn: asyncpg.Connection, *, reason: str, actor: str, cbm_version: str = CBM_VERSION
) -> Recorded:
    """A new current version for the live datasets, unless the current one is theirs."""
    async with conn.transaction():
        await _lock(conn)
        previous = await current(conn)
        datasets = await live(conn)
        if previous is not None and previous.same_pipeline(cbm_version, datasets):
            return Recorded(previous, created=False)
        tps = document(bump(previous, cbm_version, datasets), cbm_version, datasets)
        await conn.execute("UPDATE mapping.tps_version SET is_current = false WHERE is_current")
        await conn.execute(
            "INSERT INTO mapping.tps_version (version, hash, cbm_version, tps, reason, created_by, is_current) "
            "VALUES ($1, $2, $3, $4::jsonb, $5, $6, true)",
            tps.tps_version,
            tps.hash,
            tps.cbm_version,
            tps.model_dump_json(),
            reason,
            actor,
        )
        await _audit(
            conn,
            RECORDED_ACTION,
            actor,
            tps.tps_version,
            {
                "hash": tps.hash,
                "previous": previous.tps_version if previous else None,
                "datasets": len(tps.datasets),
                "reason": reason,
            },
        )
    return Recorded(tps, created=True)


async def _supersede(conn: asyncpg.Connection, spec_id: uuid.UUID) -> None:
    await conn.execute(
        "UPDATE mapping.mapping_spec SET status = 'SUPERSEDED', "
        "spec = jsonb_set(spec, '{status}', '\"SUPERSEDED\"') WHERE id = $1",
        spec_id,
    )


async def _copy(conn: asyncpg.Connection, spec_id: uuid.UUID, actor: str, now: datetime) -> uuid.UUID:
    """A new ``ACCEPTED`` version of the spec's dataset whose document is the spec's, decided by ``actor``."""
    row = await conn.fetchrow(
        "SELECT dataset_id, spec, target_entity, cbm_version, proposed_by, dry_run FROM mapping.mapping_spec "
        "WHERE id = $1",
        spec_id,
    )
    if row is None:  # pragma: no cover - a TPS names versions that exist, and versions are never deleted
        raise TransformError([f"the TPS names a mapping spec that does not exist ({spec_id})"])
    number = await conn.fetchval(
        "SELECT max(version) + 1 FROM mapping.mapping_spec WHERE dataset_id = $1", row["dataset_id"]
    )
    reviewed_at = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = _json(row["spec"])
    doc = old | {
        "version": number,
        "status": "ACCEPTED",
        "provenance": {"proposer": row["proposed_by"], "reviewed_by": actor, "reviewed_at": reviewed_at},
    }
    new_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
        "proposed_by, dry_run, decided_at, decided_by) VALUES ($1, $2, $3, 'ACCEPTED', $4, $5::jsonb, $6, $7, "
        "$8::jsonb, $9, $10)",
        new_id,
        row["dataset_id"],
        number,
        row["target_entity"],
        json.dumps(doc, ensure_ascii=False),
        row["cbm_version"],
        row["proposed_by"],
        None if row["dry_run"] is None else json.dumps(_json(row["dry_run"])),
        now,
        actor,
    )
    return new_id


async def restore(
    conn: asyncpg.Connection, version: str, *, actor: str, cbm_version: str = CBM_VERSION
) -> Restored:
    """Make ``version``'s mappings live again and record the result (see the module's docstring).
    ``TransformError`` when there is no such version."""
    async with conn.transaction():
        await _lock(conn)
        target = await stored(conn, version)
        if target is None:
            raise TransformError([f"no TPS version {version}"])
        now_live = {d.dataset_id: d for d in await live(conn)}
        wanted = {d.dataset_id: d for d in target.datasets}
        superseded: list[uuid.UUID] = []
        replaced: dict[uuid.UUID, uuid.UUID] = {}  # dataset -> its live version, superseded
        for dataset_id, d in now_live.items():
            w = wanted.get(dataset_id)
            if w is None or w.spec_hash != d.spec_hash:
                await _supersede(conn, d.mapping_spec_id)
                superseded.append(d.mapping_spec_id)
                replaced[dataset_id] = d.mapping_spec_id
        now = datetime.now(UTC)
        written: list[uuid.UUID] = []
        copies: dict[uuid.UUID, uuid.UUID] = {}  # dataset -> its new version
        for dataset_id, w in wanted.items():
            found = now_live.get(dataset_id)
            if found is None or found.spec_hash != w.spec_hash:
                copies[dataset_id] = await _copy(conn, w.mapping_spec_id, actor, now)
                written.append(copies[dataset_id])
        for dataset_id, old in replaced.items():  # what was carried from a superseded version follows it
            written.extend(await carry.follow(conn, old, copies.get(dataset_id), actor=actor, now=now))
        for dataset_id in sorted(
            replaced.keys() - copies.keys()
        ):  # a synced stream's dataset: its stream's mapping again
            if (again := await carry.again(conn, dataset_id, actor=actor, now=now)) is not None:
                written.append(again)
        recorded = await record(conn, reason=f"restored {version}", actor=actor, cbm_version=cbm_version)
        restored = Restored(recorded.tps, version, tuple(superseded), tuple(written))
        if restored.changed:
            await _audit(
                conn,
                RESTORED_ACTION,
                actor,
                recorded.tps.tps_version,
                {
                    "restored": version,
                    "superseded": [str(s) for s in superseded],
                    "written": [str(s) for s in written],
                },
            )
    return restored
