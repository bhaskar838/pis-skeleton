"""A database in an office synced over the Bridge (P5-T5b2, ADR-0178) against the Control DB as ``dcs_control_acquire``,
the platform bucket and the registry. The relay's part is played with its own login, the machine's by ``Office`` beside
a SQLite shop."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import insert, select, update
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import SyncActivities
from acquire_worker.batch import earlier_batches
from acquire_worker.bridge import BridgeActivities, bridge_job_id
from acquire_worker.checkpoints import resumable
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import (
    SYNC_REFUSED,
    BeginResult,
    BridgeAsked,
    BridgeJobInput,
    BridgeTables,
    BridgeTablesInput,
    CommitInput,
    ExtractResult,
    StreamOutcome,
)
from acquire_worker.databases import TABLE_PANEL
from acquire_worker.table_syncs import TablesReader, TableSyncActivities, table_job_id
from acquire_worker.tables_testing import Office, Relay, ended
from acquire_worker.testing import Pieces
from control_api.bootstrap import CONTROL_DB
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import BridgeJob, Source, SourceDiscovery, SyncRun, SyncState, TenantKey
from control_api.registry import RegistryActivities
from control_api.testing import seed_agent
from dcs_connector_sdk.sql.catalog import from_bytes
from dcs_connector_sdk.sql.odbc import Odbc
from dcs_connector_sdk.sql.testing import ORDERS, T0, Lite, build, change
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import (
    HOLD_MINUTES,
    SOURCE_DISCOVERY_PURPOSE,
    TABLE_ADAPTERS,
    DiscoverSourceInput,
    DiscoverSourceResult,
    RegisterBatchInput,
    SyncSourceInput,
)
from dcs_vault import Sealed, Vault, build_aad
from dcs_vault import TenantKey as VaultTenantKey

pytestmark = pytest.mark.integration

BUCKET = "dcs-test"
ORDERS_CHOICE = {"stream": "orders", "cursor": "updated_at", "key": []}
THREE = [ORDERS_CHOICE, {"stream": "audit_log"}, {"stream": "customers"}]
Meddle = Callable[[pb.Job, pb.JobFinished, Pieces], tuple[pb.JobFinished, Pieces]]


@dataclass
class Rig:
    control: Any
    s3: Any
    acts: TableSyncActivities
    relay: Relay
    admin: asyncpg.Connection
    org: dict[str, Any]
    agent: uuid.UUID
    resource: str
    source: uuid.UUID
    office: Office
    most_waiting: int = 0
    order: list[str] = field(default_factory=list)  # the kinds of jobs, as they were taken

    @property
    def sync(self) -> SyncActivities:
        return self.acts.sync

    @property
    def look(self) -> DiscoverSourceInput:
        return DiscoverSourceInput(self.org["id"], self.org["tenant_id"], str(self.source), bridge=True)

    async def run(
        self, full: tuple[str, ...] = (), trigger: str = "manual", stats: dict[str, Any] | None = None
    ) -> SyncSourceInput:
        run_id = uuid.uuid4()
        async with self.control.state.db.platform_tx() as s:
            await s.execute(
                insert(SyncRun).values(
                    id=run_id,
                    org_id=uuid.UUID(self.org["id"]),
                    source_id=self.source,
                    trigger=trigger,
                    status="queued",
                    stats=stats or {},
                )
            )
        return SyncSourceInput(
            self.org["id"], self.org["tenant_id"], str(self.source), str(run_id), list(full)
        )

    async def configure(self, **config: Any) -> None:
        async with self.control.state.db.platform_tx() as s:
            row = await s.get(Source, self.source)
            row.config = {**row.config, **config}

    async def jobs(self) -> list[BridgeJob]:
        async with self.control.state.db.platform_tx() as s:
            query = select(BridgeJob).where(BridgeJob.org_id == uuid.UUID(self.org["id"]))
            return list(await s.scalars(query.order_by(BridgeJob.created_at, BridgeJob.id)))

    async def once_asked(self, count: int, by: asyncio.Task[Any]) -> list[BridgeJob]:
        """The jobs once there are so many, however long a busy computer takes; those there are if `by` ends first."""
        async with asyncio.timeout(60):
            while len(jobs := await self.jobs()) < count and not by.done():
                await asyncio.sleep(0.02)
        return jobs

    async def states(self) -> dict[str, Any]:
        async with self.control.state.db.platform_tx() as s:
            rows = await s.scalars(select(SyncState).where(SyncState.source_id == self.source))
            return {r.stream: r.cursor for r in rows}

    async def work(self, meddle: Meddle | None = None) -> None:
        """The machine at work: a job at a time, the oldest first, as the relay gives them."""
        while True:
            waiting = [j for j in await self.jobs() if j.status == "waiting"]
            self.most_waiting = max(self.most_waiting, len(waiting))
            if waiting:
                job = pb.Job.FromString(bytes(waiting[0].spec))
                self.order.append(waiting[0].kind)
                finished, pieces = await asyncio.to_thread(self.office.answer, job)
                if meddle is not None:
                    finished, pieces = meddle(job, finished, pieces)
                await self.relay.answer(str(waiting[0].id), finished, pieces)
            await asyncio.sleep(0.02)

    @contextlib.asynccontextmanager
    async def at_work(self, meddle: Meddle | None = None) -> AsyncIterator[None]:
        task = asyncio.create_task(self.work(meddle))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def begun(self, sync: SyncSourceInput) -> BridgeTablesInput:
        """The run begun and the machine asked what the database holds; it has answered."""
        env = env_of()
        assert (await env.run(self.sync.begin, sync)).tables
        asked = await env.run(self.acts.bridge.ask, sync)
        assert asked.job_id is not None, asked
        job = BridgeJobInput(sync, asked.job_id)
        assert (await env.run(self.acts.bridge.wait, job)).outcome == "succeeded"
        return BridgeTablesInput(job, asked.panel, "wf:sync")

    async def synced(self, *full: str, meddle: Meddle | None = None) -> ExtractResult:
        """One whole sync, committed."""
        sync = await self.run(full)
        async with self.at_work(meddle):
            inp = await self.begun(sync)
            read = await env_of().run(self.acts.read_tables, inp)
        assert read.reason is None
        result: ExtractResult = await env_of().run(self.acts.extract, replace(inp, failed=read.failed))
        assert await env_of().run(self.acts.bridge.drop, inp.job) > 0 and self.left() == 0
        if result.manifest_key is not None:
            registry = RegistryActivities(
                self.control.settings, self.s3, self.control.state.workflows.activities.role_password
            )
            tenant = self.org["tenant_id"]
            await registry.register_batch(RegisterBatchInput(self.org["id"], tenant, result.manifest_key))
            await env_of().run(self.sync.commit, CommitInput(sync, result.manifest_key))
        return result

    def manifest(self, result: ExtractResult) -> Any:
        assert result.manifest_key is not None
        return json.loads(self.s3.get_object(Bucket=BUCKET, Key=result.manifest_key)["Body"].read())

    def left(self) -> int:
        """Versions of the organisation's pieces in staging, hidden ones too."""
        prefix = f"{self.relay.staging}bridge-chunks/{self.org['tenant_id']}/"
        found = self.s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
        return len(found.get("Versions", [])) + len(found.get("DeleteMarkers", []))


def env_of(attempt: int = 1, details: Any = ()) -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info, workflow_run_id=str(uuid.uuid4()), attempt=attempt, heartbeat_details=details
    )
    return env


@pytest.fixture
async def rig(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Rig]:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    (work := tmp_path / "work").mkdir()
    build(tmp_path / "shop.db")
    sync = SyncActivities(
        settings,
        db,
        Vault(build_key_service(settings)),
        s3_client,
        ConfigRegistry(db, settings, lambda: None, values_only=True),
        ConnectorRegistry({}, {"lite": Lite, "odbc": Odbc}),
        workdir=work,
        heartbeat_s=0.05,
    )
    readers = {adapter: TablesReader(adapter) for adapter in TABLE_ADAPTERS}
    bridge = BridgeActivities(sync, readers, first_look_s=0.02, look_every_s=0.05)
    _, org = await control.signup("Office Tables", "IN")
    resource, source = str(uuid.uuid4()), uuid.uuid4()
    offered = [{"id": resource, "adapter": "sql", "label": "Shop", "state": "ready", "engine": "postgres"}]
    agent = await seed_agent(cluster, org["id"], resources=offered)
    config = {"adapter": "sql", "agent_id": str(agent), "resource_id": resource, "settings": {}}
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source,
                org_id=uuid.UUID(org["id"]),
                catalog_id="lite",
                channel="bridge",
                name="Shop",
                config=config | {"tables": THREE},
                status="active",
            )
        )
    login = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    admin = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{CONTROL_DB}")
    relay = Relay(login, s3_client, BUCKET, settings.s3_staging_prefix, org["id"], org["tenant_id"])
    office = Office(tmp_path / "shop.db")
    acts = TableSyncActivities(sync, bridge)
    yield Rig(control, s3_client, acts, relay, admin, org, agent, resource, source, office)
    await admin.close()
    await login.close()
    await db.dispose()


def outcomes(result: ExtractResult) -> dict[str, tuple[str, int]]:
    return {o.stream: (o.status, o.records) for o in result.streams}


async def refused_with(coro: Any, match: str) -> None:
    with pytest.raises(ApplicationError, match=match) as err:
        await coro
    assert err.value.type == SYNC_REFUSED and err.value.non_retryable


# ------------------------------------------------------------------------------------------------------ what it holds
async def test_a_look_is_kept_as_one_of_dcss_own(rig: Rig) -> None:
    async with rig.at_work():
        found = await env_of().run(rig.acts.look, rig.look)
    assert found == DiscoverSourceResult(True, None, 6, 0)
    (job,) = await rig.jobs()
    assert (job.kind, job.source_id, job.sync_run_id) == ("discover_tables", rig.source, None)
    assert pb.Job.FromString(bytes(job.spec)).run_now  # somebody waits
    assert rig.left() == 0  # its pieces hold names: gone at once

    async with rig.control.state.db.platform_tx() as s:
        row = await s.get(SourceDiscovery, rig.source)
        key = await s.get(TenantKey, uuid.UUID(rig.org["id"]))
    tenant = rig.org["tenant_id"]
    assert row.aad == build_aad(tenant, SOURCE_DISCOVERY_PURPOSE, str(rig.source))
    assert row.looked_at <= job.created_at
    tkey = VaultTenantKey(tenant, key.kms_key_arn, bytes(key.wrapped_dek))
    opened = from_bytes(await rig.sync.vault.open(tkey, Sealed(row.ciphertext, row.nonce, row.aad)))
    orders = next(t for t in opened.tables if t.name == "orders")
    assert (orders.primary_key, orders.cursor_candidates) == (("id",), ("updated_at",))

    def unreachable(job: pb.Job, _: pb.JobFinished, pieces: Pieces) -> tuple[pb.JobFinished, Pieces]:
        return ended(pb.JOB_OUTCOME_FAILED, pb.JOB_REASON_UNREACHABLE), Pieces()

    def another(job: pb.Job, finished: pb.JobFinished, pieces: Pieces) -> tuple[pb.JobFinished, Pieces]:
        finished.parts[0].sha256 = bytes(32)
        return finished, pieces

    for meddle, reason in ((unreachable, "unreachable"), (another, "broken_answer")):
        async with rig.at_work(meddle):
            assert await env_of().run(rig.acts.look, rig.look) == DiscoverSourceResult(False, reason)
        async with rig.control.state.db.platform_tx() as s:
            later = await s.get(SourceDiscovery, rig.source)
        assert (later.reason, later.tables, later.ciphertext) == (reason, 6, row.ciphertext)
        assert rig.left() == 0


async def test_only_a_database_on_a_machine_that_offers_it_is_looked_at(rig: Rig) -> None:
    await rig.configure(resource_id=str(uuid.uuid4()))
    assert await env_of().run(rig.acts.look, rig.look) == DiscoverSourceResult(False, "resource_not_offered")
    await rig.configure(resource_id=rig.resource, agent_id=str(uuid.uuid4()))
    assert await env_of().run(rig.acts.look, rig.look) == DiscoverSourceResult(False, "agent_revoked")
    assert await rig.jobs() == []
    await rig.configure(agent_id=str(rig.agent), adapter="files")
    await refused_with(env_of().run(rig.acts.look, rig.look), "not a database")
    _, other = await rig.control.signup("Office Neighbour", "IN")
    theirs = DiscoverSourceInput(other["id"], other["tenant_id"], str(rig.source), bridge=True)
    await refused_with(env_of().run(rig.acts.look, theirs), "not this organisation's")
    await refused_with(
        env_of().run(rig.acts.look, replace(rig.look, tenant_id=other["tenant_id"])), "do not match"
    )


# ------------------------------------------------------------------------------------------------------------ a sync
async def test_chosen_tables_sync_whole_and_then_by_their_changes(rig: Rig) -> None:
    first = await rig.synced()
    assert first.check is None
    assert outcomes(first) == {"orders": ("read", 7), "audit_log": ("read", 5), "customers": ("read", 1)}
    assert [o.stream for o in first.streams] == ["orders", "audit_log", "customers"]  # as the owner has them
    assert rig.order == ["discover_tables", *["read_table"] * 3] and rig.most_waiting <= 2
    doc = rig.manifest(first)
    assert (doc["channel"], doc["connector"]["id"], doc["window"]["mode"]) == ("DATABASE", "lite", "full")
    by_stream = {s["stream"]: s for s in doc["streams"]}
    assert (by_stream["orders"]["primary_key"], by_stream["orders"]["cursor_field"]) == (["id"], "updated_at")
    assert (by_stream["customers"]["primary_key"], by_stream["audit_log"]["primary_key"]) == (["code"], [])
    kept = await rig.states()
    assert sorted(kept) == ["audit_log", "customers", "orders"]
    assert (kept["orders"]["cursor"], kept["orders"]["key"]) == ("2026-03-02T16:00:00", ["id"])

    later = T0 + timedelta(days=2)
    change(rig.office.path, update(ORDERS).where(ORDERS.c.id == 3).values(amount=999, updated_at=later))
    rig.office.asked.clear()
    second = await rig.synced()
    assert outcomes(second)["orders"][0] == "read" and outcomes(second)["orders"][1] < 7
    assert rig.office.asked[1].read_table.HasField("since")
    assert rig.manifest(second)["window"]["mode"] == "incremental"
    assert (await rig.states())["orders"]["cursor"] == later.isoformat()

    third = await rig.synced("orders")
    assert outcomes(third)["orders"] == ("read", 7)

    # moved to another machine: what was read before says nothing of the database it reads now
    await rig.configure(settings_at=datetime.now(UTC).isoformat())
    again = await rig.synced()
    assert outcomes(again)["orders"] == ("read", 7)
    assert rig.manifest(again)["window"]["mode"] == "full"


async def test_a_batch_names_the_foreign_keys_the_machine_found(rig: Rig) -> None:
    """ADR-0193: every run asks what the database holds, so nobody has to have looked."""
    await rig.configure(tables=[{"stream": "order_lines", "cursor": "modified"}, ORDERS_CHOICE])
    doc = rig.manifest(await rig.synced())
    assert doc["manifest_version"] == "2.0"
    assert {s["stream"]: s.get("foreign_keys") for s in doc["streams"]} == {
        "order_lines": [{"columns": ["order_id"], "stream": "orders", "referred_columns": ["id"]}],
        "orders": None,
    }


async def test_what_a_driver_there_reads_is_synced_the_same_way(rig: Rig) -> None:
    """An Access file or an ODBC data source (ADR-0180): the machine reads it by another adapter, and the connector
    ``odbc`` says how its tables become streams."""
    offered = [
        {"id": rig.resource, "adapter": "odbc", "label": "billing.mdb", "state": "ready", "engine": None}
    ]
    said = "UPDATE bridge_agent SET resources = $2::jsonb WHERE id = $1"
    await rig.admin.execute(said, rig.agent, json.dumps(offered))
    await rig.configure(adapter="odbc")
    async with rig.control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == rig.source).values(catalog_id="odbc"))
    async with rig.at_work():
        assert await env_of().run(rig.acts.look, rig.look) == DiscoverSourceResult(True, None, 6, 0)
    first = await rig.synced()
    assert outcomes(first) == {"orders": ("read", 7), "audit_log": ("read", 5), "customers": ("read", 1)}
    doc = rig.manifest(first)
    assert (doc["channel"], doc["connector"]) == ("DATABASE", {"id": "odbc", "version": "1.0.0"})
    assert outcomes(await rig.synced())["orders"][1] < 7  # what changed since


async def test_a_run_says_what_it_is_before_a_machine_is_asked(rig: Rig) -> None:
    env = env_of()
    sync = await rig.run()
    assert await env.run(rig.sync.begin, sync) == BeginResult(
        True, connector="lite", version="1.0.0", bridge=True, tables=True
    )
    asked: BridgeAsked = await env.run(rig.acts.bridge.ask, sync)
    assert asked.job_id == str(bridge_job_id(sync.sync_run_id)) and sorted(asked.panel) == sorted(TABLE_PANEL)
    await rig.configure(tables=[])
    assert await env.run(rig.sync.begin, await rig.run()) == BeginResult(False, "failed", "no_tables")
    async with rig.control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == rig.source).values(catalog_id="oracle"))
    assert await env.run(rig.sync.begin, await rig.run()) == BeginResult(False, "failed", "connector_unknown")


async def test_a_table_that_cannot_be_read_fails_alone(rig: Rig) -> None:
    tables = [
        {"stream": "gone"},
        {"stream": "orders", "cursor": "note"},
        {"stream": "audit_log", "key": ["at"]},  # five rows of one moment
        {"stream": "customers"},
    ]
    await rig.configure(tables=tables)
    result = await rig.synced()
    assert [(o.stream, o.status, o.reason) for o in result.streams] == [
        ("gone", "failed", "not_found"),
        ("orders", "failed", "invalid_settings"),
        ("audit_log", "failed", "key_not_unique"),
        ("customers", "read", None),
    ]
    assert sorted(await rig.states()) == ["customers"]


async def test_an_answer_that_was_changed_fails_its_table_alone(rig: Rig) -> None:
    def another(job: pb.Job, finished: pb.JobFinished, pieces: Pieces) -> tuple[pb.JobFinished, Pieces]:
        match job.read_table.table.name:
            case "orders":
                finished.parts[0].sha256 = bytes(32)
            case "audit_log":
                finished.table_read.rows += 1
        return finished, pieces

    result = await rig.synced(meddle=another)
    assert [(o.status, o.reason) for o in result.streams] == [
        ("failed", "broken_answer"),
        ("failed", "broken_answer"),
        ("read", None),
    ]


async def test_what_stops_the_machine_stops_every_table(rig: Rig) -> None:
    sync = await rig.run()
    async with rig.at_work():
        inp = await rig.begun(sync)

    def paused(job: pb.Job, _: pb.JobFinished, pieces: Pieces) -> tuple[pb.JobFinished, Pieces]:
        return ended(pb.JOB_OUTCOME_FAILED, pb.JOB_REASON_PAUSED), Pieces()

    async with rig.at_work(paused):
        read = await env_of().run(rig.acts.read_tables, inp)
    assert read == BridgeTables([StreamOutcome("customers", "failed", reason="paused")])  # never asked for
    assert [(j.status, j.reason) for j in (await rig.jobs())[1:]] == [
        ("finished", "paused"),
        ("cancelled", "paused"),
    ]
    result = await env_of().run(rig.acts.extract, replace(inp, failed=read.failed))
    assert result.manifest_key is None and {o.reason for o in result.streams} == {"paused"}
    assert len(result.streams) == 3
    assert await rig.states() == {}


async def test_a_machine_that_goes_away_is_given_up_with_the_run(rig: Rig) -> None:
    sync = await rig.run()
    async with rig.at_work():
        inp = await rig.begun(sync)
    reading = asyncio.create_task(env_of().run(rig.acts.read_tables, inp))
    first, *asked = await rig.once_asked(3, reading)
    assert [j.status for j in asked] == ["waiting", "waiting"] and not reading.done()
    assert {(j.send_by, j.deadline) for j in asked} == {(first.deadline, first.deadline)}
    # away before the time is up: the worker looks all the while, and a computer that is there is "busy"
    await rig.relay.run(
        "UPDATE bridge_agent SET last_seen_at = now() - interval '23 hours' WHERE id = $1", rig.agent
    )
    await rig.admin.execute(
        "UPDATE bridge_job SET send_by = now() - interval '2 seconds', deadline = now() - interval '1 second' "
        "WHERE sync_run_id = $1 AND status = 'waiting'",
        uuid.UUID(sync.sync_run_id),
    )
    assert await reading == BridgeTables([StreamOutcome("customers", "failed", reason="agent_offline")])


async def test_a_schedules_tables_are_held_to_the_same_hours_as_its_first_question(rig: Rig) -> None:
    for trigger, stats in (("schedule", {HOLD_MINUTES: 240}), ("manual", {HOLD_MINUTES: 240})):
        sync = await rig.run(trigger=trigger, stats=stats)
        async with rig.at_work():
            inp = await rig.begun(sync)
            await env_of().run(rig.acts.read_tables, inp)
        jobs = [
            pb.Job.FromString(bytes(j.spec))
            for j in await rig.jobs()
            if str(j.sync_run_id) == sync.sync_run_id
        ]
        assert len(jobs) == 4
        assert len({(j.run_now, j.hold_until.seconds) for j in jobs}) == 1
        assert jobs[1].run_now is (trigger == "manual")


async def test_a_retry_asks_nothing_twice_and_goes_on_from_what_was_stored(rig: Rig) -> None:
    sync = await rig.run()
    async with rig.at_work():
        inp = await rig.begun(sync)
        read = await env_of().run(rig.acts.read_tables, inp)
        jobs = {j.id for j in await rig.jobs()}
        assert await env_of(2).run(rig.acts.read_tables, inp) == read
    assert {j.id for j in await rig.jobs()} == jobs
    assert table_job_id(sync.sync_run_id, "orders") in jobs

    beats: list[Any] = []
    env = env_of()
    env.on_heartbeat = lambda *details: beats.append(details)
    whole = await env.run(rig.acts.extract, inp)
    # as a heartbeat says it that came once these two were stored: the last one may have come before
    last = ({**beats[-1][0], "done": dict.fromkeys(("orders", "audit_log"), whole.batch_id)},)
    again = await env_of(2, last).run(rig.acts.extract, inp)
    assert outcomes(again) == outcomes(whole) and again.batch_id != whole.batch_id
    # what it said was stored is stored once: the second manifest names the first attempt's files
    stored = set(resumable(last, earlier_batches(sync.sync_run_id, 2)))
    for kept in rig.manifest(again)["streams"]:
        batch = whole.batch_id if kept["stream"] in stored else again.batch_id
        assert f"batch={batch}/" in kept["bronze_uri"]
    assert stored == {"orders", "audit_log"} and len(rig.manifest(again)["streams"]) > 2


async def test_a_run_that_ends_ends_every_job_of_its_own(rig: Rig) -> None:
    other = await rig.run()
    await env_of().run(rig.acts.bridge.ask, other)
    sync = await rig.run()
    asked = await env_of().run(rig.acts.bridge.ask, sync)
    inp = BridgeTablesInput(BridgeJobInput(sync, asked.job_id), asked.panel, "wf:sync")
    finished, pieces = rig.office.answer(pb.Job.FromString(bytes((await rig.jobs())[1].spec)))
    await rig.relay.answer(asked.job_id, finished, pieces)
    reading = asyncio.create_task(env_of().run(rig.acts.read_tables, inp))
    await rig.once_asked(4, reading)  # the other run's, this one's first and its two tables
    assert await env_of().run(rig.acts.bridge.drop, inp.job) == len(pieces)
    assert (await reading).failed[0].reason == "run_ended"  # whoever still waits is told
    kept = {(str(j.sync_run_id) == sync.sync_run_id, j.status) for j in await rig.jobs()}
    assert kept == {(False, "waiting"), (True, "finished"), (True, "cancelled")}


async def test_a_source_moved_meanwhile_or_another_run_is_refused(rig: Rig) -> None:
    async with rig.at_work():
        inp = await rig.begun(await rig.run())
    await rig.configure(resource_id=str(uuid.uuid4()))
    await refused_with(env_of().run(rig.acts.read_tables, inp), "moved to another machine")
    await refused_with(env_of().run(rig.acts.extract, inp), "moved to another machine")
    await rig.configure(resource_id=rig.resource)
    another = replace(inp, job=replace(inp.job, sync=await rig.run()))
    await refused_with(env_of().run(rig.acts.read_tables, another), "not this run's")


async def test_a_catalog_that_is_broken_ends_the_run(rig: Rig) -> None:
    async with rig.at_work():
        inp = await rig.begun(await rig.run())
    await rig.admin.execute(
        "UPDATE bridge_chunk SET sha256 = $2 WHERE job_id = $1", uuid.UUID(inp.job.job_id), bytes(32)
    )
    assert await env_of().run(rig.acts.read_tables, inp) == BridgeTables(reason="broken_answer")
    assert (await env_of().run(rig.acts.extract, inp)).check == "broken_answer"


def test_the_reader_only_asks() -> None:
    reader = TablesReader()
    with pytest.raises(ValueError, match="no file"):
        reader.files(pb.JobFinished())
    assert reader.remember(None, pb.Job(), pb.JobFinished()) is None
