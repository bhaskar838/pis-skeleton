"""TPS versions, restores and replays in a real tenant DB, as the worker role (ADR-0068).

The replays here run as the transform worker's ``transform.replay`` does (``replay.begin``, one ``prepare`` and
``load`` per planned dataset, ``replay.finish``, all in one transaction), with local Bronze parts instead of S3.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import qi
from dcs_cbm.tps import spec_hash
from dcs_transform import TransformError, core_id, load, prepare, replay, tps

pytestmark = pytest.mark.integration

T1 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
T2 = datetime(2026, 11, 8, 10, 0, tzinfo=UTC)
LATER = [
    ("M1", "Asha Iyer", "98123 45678", "05/08/1990", "Silver", "1,000", "North", None, None),
    ("M5", "Kabir", None, "01/01/2001", None, None, None, None, None),
]
PERSON = "user:0b9c6a4e-2f51-4f0e-9d3b-7f0c1d2e3a4b"


@dataclass
class Tenant:
    id: str
    rw: asyncpg.Connection


@pytest.fixture
async def tenant(control: Any, cluster: Any) -> AsyncIterator[Tenant]:
    _, org = await control.signup(f"Replay {uuid.uuid4().hex[:8]}", "IN")
    password = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    rw = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=password,
        database=org["tenant_id"],
    )
    try:
        yield Tenant(org["tenant_id"], rw)
    finally:
        await rw.close()


@dataclass
class Pipeline:
    """A tenant's datasets, their Bronze parts on disk and their spec versions, as the workers leave them."""

    t: Tenant
    root: Path
    parts: dict[uuid.UUID, tuple[Path, list[Path]]]
    write: Any  # the conftest's write_parts

    async def dataset(self, shape: Any, rows: Any, extracted_at: datetime) -> uuid.UUID:
        batch, dataset = uuid.uuid4(), uuid.uuid4()
        await self.t.rw.execute(
            "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, "
            "manifest_uri, extracted_at, status) VALUES ($1, $2, 'FILE', '1.0', '{}'::jsonb, 's3://b/m.json', $3, "
            "'committed')",
            batch,
            shape.source,
            extracted_at,
        )
        snapshot = {"columns": [{"name": c, "original": c, "type": "string"} for c in shape.columns]}
        await self.t.rw.execute(
            "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, "
            "schema_snapshot, schema_hash, row_count) VALUES ($1, $2, $3, $4, 'Sheet', 's3://b/x/', $5::jsonb, "
            "'sha256:x', 0)",
            dataset,
            batch,
            shape.source,
            shape.stream,
            json.dumps(snapshot),
        )
        work = self.root / dataset.hex
        self.parts[dataset] = (work, self.write(work / "parts", list(shape.columns), list(rows)))
        return dataset

    async def spec(
        self, base: dict[str, Any], dataset: uuid.UUID, version: int = 1, status: str = "AUTO_ACCEPTED"
    ) -> uuid.UUID:
        doc = copy.deepcopy(base) | {"dataset_id": str(dataset), "version": version, "status": status}
        if status in ("ACCEPTED", "REJECTED"):  # a person decided: the contract wants the review recorded
            doc["provenance"] |= {"reviewed_by": PERSON, "reviewed_at": "2026-12-10T12:00:00Z"}
        spec_id = uuid.uuid4()
        await self.t.rw.execute(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, decided_at, decided_by) VALUES ($1, $2, $3, $4, $5, $6::jsonb, '0.5', $7, now(), "
            "'system')",
            spec_id,
            dataset,
            version,
            status,
            doc["target_entity"],
            json.dumps(doc),
            doc["provenance"]["proposer"],
        )
        return spec_id

    async def supersede(self, spec_id: uuid.UUID) -> None:
        await self.t.rw.execute(
            "UPDATE mapping.mapping_spec SET status = 'SUPERSEDED', "
            "spec = jsonb_set(spec, '{status}', '\"SUPERSEDED\"') WHERE id = $1",
            spec_id,
        )

    async def load(self, spec_id: uuid.UUID) -> None:
        prepared = await prepare(self.t.rw, self.t.id, spec_id)
        work, files = self.parts[prepared.dataset.id]
        await load(self.t.rw, prepared, files, work, threads=1, memory_mb=256, batch_rows=2)

    async def replay(
        self, *, version: str | None = None, from_batch: uuid.UUID | None = None, actor: str = PERSON
    ) -> replay.Begun:
        """A replay as ``transform.replay`` runs it."""
        async with self.t.rw.transaction():
            begun = await replay.begin(self.t.rw, actor=actor, version=version, from_batch=from_batch)
            loaded = []
            for item in begun.plan:
                prepared = await prepare(self.t.rw, self.t.id, item.spec_id)
                work, files = self.parts[item.dataset_id]
                loaded.append(
                    await load(self.t.rw, prepared, files, work, threads=1, memory_mb=256, batch_rows=2)
                )
            await replay.finish(self.t.rw, begun, loaded, actor=actor)
        return begun

    async def digest(self, *, without: tuple[str, ...] = ("ingested_at",)) -> str:
        """A hash of every core row, table by table, without the columns ``without`` names."""
        h = hashlib.sha256()
        for entity in CBM.entities:
            rows = await self.t.rw.fetch(
                f"SELECT (to_jsonb(c) - $1::text[])::text AS r FROM core.{qi(entity.table)} c ORDER BY 1",
                list(without),
            )
            h.update(entity.table.encode())
            for r in rows:
                h.update(r["r"].encode())
        return h.hexdigest()

    async def people(self) -> list[tuple[Any, ...]]:
        rows = await self.t.rw.fetch(
            "SELECT id, full_name, valid_from, valid_to, is_current, tps_version FROM core.person "
            "ORDER BY id, valid_from"
        )
        return [tuple(r) for r in rows]


@pytest.fixture
def pipe(tenant: Tenant, tmp_path: Path, write_parts: Any) -> Pipeline:
    return Pipeline(tenant, tmp_path, {}, write_parts)


async def current_row(t: Tenant) -> dict[str, Any]:
    row = await t.rw.fetchrow(
        "SELECT version, hash, reason, created_by, tps FROM mapping.tps_version WHERE is_current"
    )
    return dict(row) if row else {}


async def test_tps_versions_follow_the_live_mappings(
    pipe: Pipeline, members: Any, members_spec: dict[str, Any]
) -> None:
    t = pipe.t
    assert await tps.current(t.rw) is None
    first = await pipe.dataset(members, members.rows, T1)
    a1 = await pipe.spec(members_spec, first)
    recorded = await tps.record(t.rw, reason="test", actor="mapping-worker", cbm_version="0.9")
    assert recorded.created and recorded.tps.tps_version == "1.0.0"
    [entry] = recorded.tps.datasets
    assert (entry.dataset_id, entry.mapping_spec_id, entry.mapping_spec_version) == (first, a1, 1)
    assert entry.spec_hash == spec_hash(members_spec | {"dataset_id": str(first)})
    assert [(s.source_id, s.streams) for s in recorded.tps.sources] == [(members.source, (members.stream,))]
    row = await current_row(t)
    assert (row["version"], row["hash"], row["reason"], row["created_by"]) == (
        "1.0.0",
        recorded.tps.hash,
        "test",
        "mapping-worker",
    )
    assert (await tps.current(t.rw)) == recorded.tps
    # Nothing changed: no new version.
    again = await tps.record(t.rw, reason="again", actor="mapping-worker", cbm_version="0.9")
    assert not again.created and again.tps == recorded.tps

    second = await pipe.dataset(members, LATER, T2)
    b1 = await pipe.spec(members_spec, second)
    assert (await tps.record(t.rw, reason="b", actor=PERSON, cbm_version="0.9")).tps.tps_version == "1.1.0"
    # Another mapping for the first dataset: a patch.
    await pipe.supersede(a1)
    changed = copy.deepcopy(members_spec)
    changed["fields"]["full_name"]["expr"] = 'upper(trim(col("Name")))'
    a2 = await pipe.spec(changed, first, version=2)
    patched = await tps.record(t.rw, reason="a2", actor=PERSON, cbm_version="0.9")
    assert patched.tps.tps_version == "1.1.1"
    assert {d.dataset_id: d.mapping_spec_id for d in patched.tps.datasets} == {first: a2, second: b1}
    # A person confirms an auto-accepted version: the same pipeline.
    await t.rw.execute(
        "UPDATE mapping.mapping_spec SET status = 'ACCEPTED', spec = jsonb_set(spec, '{status}', '\"ACCEPTED\"') "
        "WHERE id = $1",
        a2,
    )
    assert not (await tps.record(t.rw, reason="confirmed", actor=PERSON, cbm_version="0.9")).created
    # The CBM moved on: a major version.
    assert (
        await tps.record(t.rw, reason="cbm", actor="mapping-worker", cbm_version="1.0")
    ).tps.tps_version == ("2.0.0")

    versions = await t.rw.fetch(
        "SELECT version, is_current FROM mapping.tps_version ORDER BY created_at, version"
    )
    assert [(r["version"], r["is_current"]) for r in versions] == [
        ("1.0.0", False),
        ("1.1.0", False),
        ("1.1.1", False),
        ("2.0.0", True),
    ]
    audited = await t.rw.fetch(
        "SELECT actor_type, actor_id, target_id FROM audit_local.event WHERE action = $1 ORDER BY id",
        tps.RECORDED_ACTION,
    )
    assert [tuple(r) for r in audited] == [
        ("system", "mapping-worker", "1.0.0"),
        ("user", PERSON.removeprefix("user:"), "1.1.0"),
        ("user", PERSON.removeprefix("user:"), "1.1.1"),
        ("system", "mapping-worker", "2.0.0"),
    ]
    # The history is kept: a version is never changed nor deleted by the worker role.
    with pytest.raises(asyncpg.RaiseError, match="a TPS version is immutable"):
        await t.rw.execute("UPDATE mapping.tps_version SET reason = 'x' WHERE version = '1.0.0'")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await t.rw.execute("DELETE FROM mapping.tps_version")


async def test_a_restore_makes_the_older_mappings_live_again(
    pipe: Pipeline, members: Any, members_spec: dict[str, Any]
) -> None:
    t = pipe.t
    first = await pipe.dataset(members, members.rows, T1)
    a1 = await pipe.spec(members_spec, first)
    await tps.record(t.rw, reason="a", actor="mapping-worker", cbm_version="0.9")  # 1.0.0: the first dataset
    second = await pipe.dataset(members, LATER, T2)
    b1 = await pipe.spec(members_spec, second)
    old = (await tps.record(t.rw, reason="b", actor="mapping-worker", cbm_version="0.9")).tps  # 1.1.0
    await pipe.supersede(a1)
    changed = copy.deepcopy(members_spec)
    changed["fields"]["full_name"]["expr"] = 'upper(trim(col("Name")))'
    a2 = await pipe.spec(changed, first, version=2, status="ACCEPTED")
    await tps.record(t.rw, reason="a2", actor=PERSON, cbm_version="0.9")  # 1.1.1

    restored = await tps.restore(t.rw, "1.1.0", actor=PERSON, cbm_version="0.9")
    assert restored.changed and restored.superseded == (a2,) and len(restored.written) == 1
    assert restored.tps.tps_version == "1.1.2" and restored.tps.hash == old.hash  # the same pipeline again
    (a3,) = restored.written
    copied = await t.rw.fetchrow(
        "SELECT version, status, spec, proposed_by, decided_by, cbm_version FROM mapping.mapping_spec WHERE id = $1",
        a3,
    )
    doc = json.loads(copied["spec"])
    assert (copied["version"], copied["status"], copied["proposed_by"], copied["decided_by"]) == (
        3,
        "ACCEPTED",
        "template:members@1",
        PERSON,
    )
    assert (doc["version"], doc["status"], doc["fields"]) == (3, "ACCEPTED", members_spec["fields"])
    assert (
        doc["provenance"]["proposer"] == "template:members@1" and doc["provenance"]["reviewed_by"] == PERSON
    )
    assert await t.rw.fetchval("SELECT status FROM mapping.mapping_spec WHERE id = $1", a2) == "SUPERSEDED"
    assert {d.dataset_id: d.mapping_spec_id for d in restored.tps.datasets} == {first: a3, second: b1}
    row = await current_row(t)
    assert (row["version"], row["reason"]) == ("1.1.2", "restored 1.1.0")
    # The restored version again: nothing to do.
    again = await tps.restore(t.rw, "1.1.0", actor=PERSON, cbm_version="0.9")
    assert not again.changed and again.tps.tps_version == "1.1.2"
    # The first version held the first dataset only: the second leaves the pipeline.
    back = await tps.restore(t.rw, "1.0.0", actor=PERSON, cbm_version="0.9")
    assert back.superseded == (b1,) and back.written == () and back.tps.tps_version == "1.2.0"
    assert [d.dataset_id for d in back.tps.datasets] == [first]
    restores = await t.rw.fetch(
        "SELECT target_id, details FROM audit_local.event WHERE action = $1 ORDER BY id", tps.RESTORED_ACTION
    )
    assert [(r["target_id"], json.loads(r["details"])["restored"]) for r in restores] == [
        ("1.1.2", "1.1.0"),
        ("1.2.0", "1.0.0"),
    ]
    with pytest.raises(TransformError, match=r"no TPS version 9\.9\.9"):
        await tps.restore(t.rw, "9.9.9", actor=PERSON)


async def built(
    pipe: Pipeline, members: Any, members_spec: dict[str, Any], ad_spend: Any
) -> dict[str, uuid.UUID]:
    """The members sheet and a day-by-day ad spend sheet (a fact) at T1 (TPS 1.0.0), then a later batch of the
    members sheet at T2 (1.1.0), loaded one by one as the transform worker loads them."""
    first = await pipe.dataset(members, members.rows, T1)
    ads = await pipe.dataset(ad_spend, ad_spend.rows, T1)
    specs = {"first": await pipe.spec(members_spec, first), "ads": await pipe.spec(ad_spend.spec(), ads)}
    await tps.record(pipe.t.rw, reason="accepted", actor="mapping-worker")
    second = await pipe.dataset(members, LATER, T2)
    specs["second"] = await pipe.spec(members_spec, second)
    await tps.record(pipe.t.rw, reason="accepted", actor="mapping-worker")
    for key in ("first", "ads", "second"):
        await pipe.load(specs[key])
    return {"first": first, "ads": ads, "second": second} | {f"{k}_spec": v for k, v in specs.items()}


async def test_a_replay_rebuilds_the_same_core(
    pipe: Pipeline, members: Any, members_spec: dict[str, Any], ad_spend: Any
) -> None:
    """Plan §4: the same TPS version over the same Bronze gives byte-identical core rows (``ingested_at`` is when a
    row was written, the one column that may differ)."""
    ids = await built(pipe, members, members_spec, ad_spend)
    as_loaded = await pipe.digest()
    begun = await pipe.replay()
    assert begun.tps.tps_version == "1.1.0" and begun.restored is None and begun.since is None
    assert [p.dataset_id for p in begun.plan][-1] == ids["second"]  # the later batch last
    assert {p.dataset_id for p in begun.plan[:2]} == {ids["first"], ids["ads"]}
    assert begun.rewound == await pipe.t.rw.fetchval(
        "SELECT (SELECT count(*) FROM core.person) + (SELECT count(*) FROM core.membership) "
        "+ (SELECT count(*) FROM core.ad_performance_daily)"
    )
    once = await pipe.digest()
    assert once == as_loaded  # the loads stamped the same TPS version: the replay wrote the same rows
    await pipe.replay()
    assert await pipe.digest() == once
    for entity in CBM.entities:  # from nothing at all
        await pipe.t.rw.execute(f"DELETE FROM core.{qi(entity.table)}")
    await pipe.replay()
    assert await pipe.digest() == once
    pid = core_id(pipe.t.id, "person", members.source, members.stream, "M1")
    history = [p for p in await pipe.people() if p[0] == pid]
    assert [(name, start, end, now) for _, name, start, end, now, _ in history] == [
        ("Asha R", T1, T2, False),
        ("Asha Iyer", T2, None, True),
    ]
    audited = await pipe.t.rw.fetchrow(
        "SELECT actor_type, target_id, details FROM audit_local.event WHERE action = $1 ORDER BY id DESC LIMIT 1",
        replay.AUDIT_ACTION,
    )
    details = json.loads(audited["details"])
    assert (audited["actor_type"], audited["target_id"], details["datasets"], details["restored"]) == (
        "user",
        "1.1.0",
        3,
        None,
    )


async def test_a_changed_mapping_is_replayed_and_the_old_one_restored(
    pipe: Pipeline, members: Any, members_spec: dict[str, Any], ad_spend: Any
) -> None:
    """Plan §4: change a mapping, replay, core is updated; the old version can be restored."""
    ids = await built(pipe, members, members_spec, ad_spend)
    before = await pipe.digest(without=("ingested_at", "tps_version"))
    # The Workbench's edit (P2-T13b): a new version of the first batch's mapping replaces the live one.
    await pipe.supersede(ids["first_spec"])
    changed = copy.deepcopy(members_spec)
    changed["fields"]["full_name"]["expr"] = 'upper(trim(col("Name")))'
    await pipe.spec(changed, ids["first"], version=2, status="ACCEPTED")
    await tps.record(pipe.t.rw, reason="edited", actor=PERSON)
    begun = await pipe.replay()
    assert begun.tps.tps_version == "1.1.1"
    pid = core_id(pipe.t.id, "person", members.source, members.stream, "M1")
    history = [p for p in await pipe.people() if p[0] == pid]
    assert [(name, now, stamp) for _, name, _, _, now, stamp in history] == [
        ("ASHA R", False, "1.1.1"),  # the first batch, as the new mapping reads it
        ("Asha Iyer", True, "1.1.1"),  # the second batch's own mapping did not change
    ]
    # Restore 1.1.0 and replay: core is what the loads built.
    back = await pipe.replay(version="1.1.0")
    assert back.restored == "1.1.0" and back.tps.tps_version == "1.1.2"
    assert await pipe.digest(without=("ingested_at", "tps_version")) == before
    # 1.0.0 had no second batch: a replay with it leaves that batch's rows out.
    first_only = await pipe.replay(version="1.0.0")
    assert first_only.tps.tps_version == "1.2.0" and [p.dataset_id for p in first_only.plan] != []
    assert ids["second"] not in {p.dataset_id for p in first_only.plan}
    history = [p for p in await pipe.people() if p[0] == pid]
    assert [(name, end, now) for _, name, _, end, now, _ in history] == [("Asha R", None, True)]
    kabir = core_id(pipe.t.id, "person", members.source, members.stream, "M5")
    assert [p for p in await pipe.people() if p[0] == kabir] == []
    # A replay with the current version changes nothing more.
    again = await pipe.digest()
    assert (await pipe.replay()).restored is None and await pipe.digest() == again


async def test_a_replay_from_a_batch_rebuilds_from_there(
    pipe: Pipeline, members: Any, members_spec: dict[str, Any], ad_spend: Any
) -> None:
    ids = await built(pipe, members, members_spec, ad_spend)
    whole = await pipe.digest()
    batch = await pipe.t.rw.fetchval(
        "SELECT batch_id FROM raw_registry.raw_dataset WHERE id = $1", ids["second"]
    )
    earlier = await pipe.t.rw.fetch(
        "SELECT * FROM core.person WHERE batch_id <> $1 ORDER BY id, valid_from", batch
    )
    begun = await pipe.replay(from_batch=batch)
    assert [p.dataset_id for p in begun.plan] == [ids["second"]] and begun.since == T2
    assert begun.rewound == await pipe.t.rw.fetchval(
        "SELECT (SELECT count(*) FROM core.person WHERE batch_id = $1) "
        "+ (SELECT count(*) FROM core.membership WHERE batch_id = $1)",
        batch,
    )
    assert await pipe.digest() == whole
    # The earlier batch's rows were not written again: even when they were written stays the same. The version the
    # later batch closed was opened by the rewind and closed again, as it was.
    later = await pipe.t.rw.fetch(
        "SELECT * FROM core.person WHERE batch_id <> $1 ORDER BY id, valid_from", batch
    )
    assert [dict(r) for r in later] == [dict(r) for r in earlier]
    with pytest.raises(TransformError, match="no such batch"):
        await pipe.replay(from_batch=uuid.uuid4())


async def test_a_replay_needs_its_own_transaction(pipe: Pipeline) -> None:
    with pytest.raises(TransformError, match="a replay runs in one transaction"):
        await replay.begin(pipe.t.rw, actor=PERSON)
