"""A sync over the Bridge (P5-T3d2, ADR-0160 §7) against the Control DB as ``dcs_control_acquire`` and the object store,
the relay's part played with its own login: the job asked once, waited for, its pieces made into files in staging and
then dropped; what is remembered; and every way a machine or its answer can fail."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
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
from acquire_worker.bridge import BridgeActivities, bridge_job_id
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import (
    SYNC_REFUSED,
    BeginResult,
    BridgeAnswer,
    BridgeAsked,
    BridgeCollected,
    BridgeJobInput,
    CommitResult,
)
from acquire_worker.testing import Books, Pieces, answered
from control_api.bootstrap import CONTROL_DB
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import BridgeAgent, BridgeChunk, BridgeJob, Source, SyncRun, SyncState
from control_api.testing import seed_agent
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import (
    HOLD_MINUTES,
    DriveFile,
    ListCompaniesInput,
    ListCompaniesResult,
    SyncSourceInput,
    bridge_chunk_key,
    bridge_job_prefix,
    drive_upload_id,
)
from dcs_vault import Vault

pytestmark = pytest.mark.integration

BUCKET = "dcs-test"
LEDGERS = b"<ENVELOPE>" + b"<LEDGER NAME='Asha'/>" * 300 + b"</ENVELOPE>"


@dataclass
class Rig:
    control: Any
    s3: Any
    relay: asyncpg.Connection  # as dcs_control_bridge
    admin: asyncpg.Connection  # no login of DCS's may change what a job says
    acts: BridgeActivities
    org: dict[str, Any]
    agent: uuid.UUID
    resource: str
    source: uuid.UUID

    async def run(
        self, trigger: str = "schedule", again: bool = False, stats: dict[str, Any] | None = None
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
        full = ["tally"] if again else []
        return SyncSourceInput(self.org["id"], self.org["tenant_id"], str(self.source), str(run_id), full)

    async def asked(self, inp: SyncSourceInput) -> BridgeJobInput:
        found = await ActivityEnvironment().run(self.acts.ask, inp)
        assert found.job_id is not None, found
        return BridgeJobInput(inp, found.job_id)

    async def job(self, job_id: str) -> BridgeJob:
        async with self.control.state.db.platform_tx() as s:
            row: BridgeJob | None = await s.get(BridgeJob, uuid.UUID(job_id))
        assert row is not None
        return row

    async def as_relay(self, sql: str, *args: Any) -> None:
        async with self.relay.transaction():
            await self.relay.execute("SELECT set_config('app.org_id', $1, true)", self.org["id"])
            await self.relay.execute(sql, *args)

    async def answer(self, job_id: str, finished: pb.JobFinished, pieces: Pieces, attempt: int = 1) -> None:
        """What the relay does with a machine's answer."""
        job = uuid.UUID(job_id)
        for index, (data, compression) in enumerate(pieces):
            self.s3.put_object(Bucket=BUCKET, Key=self.key(job_id, attempt, index), Body=data)
            await self.as_relay(
                "INSERT INTO bridge_chunk (job_id, attempt, index, org_id, size, sha256, compression) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                job,
                attempt,
                index,
                uuid.UUID(self.org["id"]),
                len(data),
                hashlib.sha256(data).digest(),
                compression,
            )
        outcome = pb.JobOutcome.Name(finished.outcome).removeprefix("JOB_OUTCOME_").lower()
        reason = (
            pb.JobReason.Name(finished.reason).removeprefix("JOB_REASON_").lower()
            if finished.reason
            else None
        )
        await self.as_relay(
            "UPDATE bridge_job SET status = 'finished', attempt = $2, next_index = $3, received = $4, "
            "finished_at = now(), outcome = $5, reason = $6, result = $7 WHERE id = $1",
            job,
            attempt,
            len(pieces),
            sum(len(d) for d, _ in pieces),
            outcome,
            reason,
            finished.SerializeToString(),
        )

    def key(self, job_id: str, attempt: int, index: int) -> str:
        return bridge_chunk_key(
            self.acts.sync.settings.s3_staging_prefix, self.org["tenant_id"], job_id, attempt, index
        )

    def left(self, job_id: str) -> int:
        """Versions of the job's pieces in staging, hidden ones too."""
        prefix = bridge_job_prefix(self.acts.sync.settings.s3_staging_prefix, self.org["tenant_id"], job_id)
        found = self.s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
        return len(found.get("Versions", [])) + len(found.get("DeleteMarkers", []))


@pytest.fixture
async def rig(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Rig]:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    sync = SyncActivities(
        settings,
        db,
        Vault(build_key_service(settings)),
        s3_client,
        config,
        ConnectorRegistry({}),
        bridge={"tally": "0.1.0"},
        workdir=tmp_path,
        heartbeat_s=0.05,
    )
    _, org = await control.signup("Bridge Readers", "IN")
    resource, source = str(uuid.uuid4()), uuid.uuid4()
    offered = [{"id": resource, "adapter": "tally", "label": "Accounts", "state": "ready", "engine": None}]
    agent = await seed_agent(cluster, org["id"], resources=offered)
    config_doc = {
        "adapter": "tally",
        "agent_id": str(agent),
        "resource_id": resource,
        "settings": {"company": "Asha Traders"},
    }
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source,
                org_id=uuid.UUID(org["id"]),
                catalog_id="tally_prime",
                channel="bridge",
                name="Tally",
                config=config_doc,
                status="active",
            )
        )
    relay = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    admin = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{CONTROL_DB}")
    acts = BridgeActivities(sync, {"tally": Books()}, first_look_s=0.02, look_every_s=0.05)
    yield Rig(control, s3_client, relay, admin, acts, org, agent, resource, source)
    await admin.close()
    await relay.close()
    await db.dispose()


async def test_a_machine_is_asked_and_its_answer_becomes_files(rig: Rig) -> None:
    env, acts = ActivityEnvironment(), rig.acts
    inp = await rig.run()
    assert await env.run(acts.sync.begin, inp) == BeginResult(
        True, connector="tally", version="0.1.0", bridge=True
    )
    before = datetime.now(UTC)
    job = await rig.asked(inp)
    assert await rig.asked(inp) == job  # a retry asks nothing twice
    row = await rig.job(job.job_id)
    assert row.id == bridge_job_id(inp.sync_run_id)
    assert (
        row.status,
        row.kind,
        row.agent_id,
        row.source_id,
        str(row.sync_run_id),
        str(row.resource_id),
    ) == (
        "waiting",
        "export_tally",
        rig.agent,
        rig.source,
        inp.sync_run_id,
        rig.resource,
    )
    assert before + timedelta(hours=21) < row.send_by < before + timedelta(hours=23)  # the panel's 22 hours
    assert row.deadline == row.send_by + timedelta(hours=24) and row.max_bytes == 20 << 30
    spec = pb.Job.FromString(row.spec)
    assert spec.export_tally.company.name == "Asha Traders" and not spec.run_now
    assert not spec.export_tally.HasField("unless_unchanged")  # nothing is remembered yet

    waiting = asyncio.create_task(env.run(acts.wait, job))
    await asyncio.sleep(0.2)
    assert not waiting.done()
    finished, pieces = answered(
        (pb.TALLY_MASTER_GROUPS, b"<GROUPS/>"), (pb.TALLY_MASTER_LEDGERS, LEDGERS), altered=7
    )
    rig.s3.put_object(Bucket=BUCKET, Key=rig.key(job.job_id, 1, 9), Body=b"an earlier attempt's")
    await rig.answer(job.job_id, finished, pieces, attempt=2)
    received = sum(len(d) for d, _ in pieces)
    assert await waiting == BridgeAnswer("succeeded", None, len(pieces), received)

    collected = await env.run(acts.collect, job)
    assert collected == await env.run(acts.collect, job)  # a retry stores the same files
    staging, tenant = acts.sync.settings.s3_staging_prefix, rig.org["tenant_id"]
    want = []
    for name, document in (("groups.xml", b"<GROUPS/>"), ("ledgers.xml", LEDGERS)):
        sha = hashlib.sha256(document).hexdigest()
        upload = drive_upload_id(inp.sync_run_id, name, sha)
        key = f"{staging}bridge/{tenant}/{upload}"
        want.append(DriveFile(upload, name, name, sha, len(document), key, "application/xml"))
        assert rig.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read() == document
    assert collected == BridgeCollected(want)
    assert list(acts.sync.workdir.iterdir()) == []  # type: ignore[union-attr]

    assert await env.run(acts.commit, job) == CommitResult(1)
    async with rig.control.state.db.platform_tx() as s:
        state = (await s.scalars(select(SyncState).where(SyncState.source_id == rig.source))).one()
    assert (state.stream, state.cursor["masters"], state.connector_version) == ("tally", 7, "tally/0.1.0")

    assert rig.left(job.job_id) == len(pieces) + 1
    assert await env.run(acts.drop, job) == len(pieces) + 1
    assert rig.left(job.job_id) == 0 and await env.run(acts.drop, job) == 0
    async with acts.sync.db.org_tx(row.org_id, None) as s:
        assert (await s.scalars(select(BridgeChunk.index).where(BridgeChunk.job_id == row.id))).all() == []
    assert (await rig.job(job.job_id)).status == "finished"  # the record stays

    # the next job says what DCS has, unless the owner asked for everything again
    later = pb.Job.FromString((await rig.job((await rig.asked(await rig.run("manual"))).job_id)).spec)
    assert later.export_tally.unless_unchanged.masters == 7 and later.run_now
    whole = pb.Job.FromString((await rig.job((await rig.asked(await rig.run(again=True))).job_id)).spec)
    assert not whole.export_tally.HasField("unless_unchanged")


async def test_a_schedules_job_says_how_long_office_hours_may_hold_it(rig: Rig) -> None:
    """ADR-0164 §4: what the firing decided goes with the job; a person's job is held back by nothing."""

    async def asked(trigger: str, stats: dict[str, Any]) -> tuple[pb.Job, datetime]:
        row = await rig.job((await rig.asked(await rig.run(trigger, stats=stats))).job_id)
        return pb.Job.FromString(row.spec), row.created_at

    night, at = await asked("schedule", {HOLD_MINUTES: 240})
    assert not night.run_now and night.hold_until.ToDatetime(UTC) == at + timedelta(hours=4)
    often, at = await asked("schedule", {HOLD_MINUTES: 0})
    assert not often.run_now and often.hold_until.ToDatetime(UTC) == at
    person, _ = await asked("manual", {HOLD_MINUTES: 240})
    assert person.run_now and not person.HasField("hold_until")


def companies_env() -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = replace(env.info, workflow_run_id=str(uuid.uuid4()))
    return env


async def test_the_companies_open_on_a_machine_are_asked_for(rig: Rig) -> None:
    env = companies_env()
    inp = ListCompaniesInput(rig.org["id"], rig.org["tenant_id"], str(rig.agent), rig.resource)
    job_id, before = str(bridge_job_id(env.info.workflow_run_id)), datetime.now(UTC)
    asking = asyncio.create_task(env.run(rig.acts.companies, inp))
    await asyncio.sleep(0.3)
    row = await rig.job(job_id)
    assert (row.kind, row.source_id, row.sync_run_id, str(row.resource_id)) == (
        "list_tally_companies",
        None,
        None,
        rig.resource,
    )
    spec = pb.Job.FromString(row.spec)
    assert spec.run_now and spec.HasField("list_tally_companies")  # somebody waits
    assert row.send_by < before + timedelta(minutes=2) and row.deadline < before + timedelta(minutes=6)
    assert not asking.done()
    finished = pb.JobFinished(outcome=pb.JOB_OUTCOME_SUCCEEDED)
    finished.tally_companies.companies.add(company=pb.TallyCompanyRef(guid="g-1", name="Asha Traders"))
    await rig.answer(job_id, finished, [])
    assert await asking == ListCompaniesResult(job_id, None)  # where the answer is, never a company
    assert await env.run(rig.acts.companies, inp) == ListCompaniesResult(job_id, None)  # a retry asks nothing

    env = companies_env()
    asking = asyncio.create_task(env.run(rig.acts.companies, inp))
    await asyncio.sleep(0.3)
    unreachable = pb.JobFinished(outcome=pb.JOB_OUTCOME_FAILED, reason=pb.JOB_REASON_UNREACHABLE)
    await rig.answer(str(bridge_job_id(env.info.workflow_run_id)), unreachable, [])
    assert await asking == ListCompaniesResult(None, "unreachable")


async def test_companies_are_asked_only_of_a_machine_that_may_answer(rig: Rig) -> None:
    org, tenant = rig.org["id"], rig.org["tenant_id"]
    for agent, resource, reason in (
        (str(uuid.uuid4()), rig.resource, "agent_revoked"),
        (str(rig.agent), str(uuid.uuid4()), "resource_not_offered"),
    ):
        asked = ListCompaniesInput(org, tenant, agent, resource)
        assert await companies_env().run(rig.acts.companies, asked) == ListCompaniesResult(None, reason)
    with pytest.raises(ApplicationError) as err:
        await companies_env().run(
            rig.acts.companies, ListCompaniesInput(org, "t_zzzzzzzzzz", str(rig.agent), rig.resource)
        )
    assert err.value.type == SYNC_REFUSED

    env = companies_env()  # one that never takes the job: DCS gives it up
    asking = asyncio.create_task(
        env.run(rig.acts.companies, ListCompaniesInput(org, tenant, str(rig.agent), rig.resource))
    )
    await asyncio.sleep(0.3)
    job_id = bridge_job_id(env.info.workflow_run_id)
    await rig.admin.execute(
        "UPDATE bridge_job SET send_by = now() - interval '1 second' WHERE id = $1", job_id
    )
    assert await asking == ListCompaniesResult(None, "agent_busy")
    assert (await rig.job(str(job_id))).status == "cancelled"


async def test_nothing_is_asked_of_a_machine_that_may_not_answer(rig: Rig) -> None:
    env = ActivityEnvironment()

    async def with_source(**config: Any) -> None:
        async with rig.control.state.db.platform_tx() as s:
            row = await s.get(Source, rig.source)
            row.config = {**row.config, **config}

    inp = await rig.run()
    await with_source(resource_id=str(uuid.uuid4()))
    assert await env.run(rig.acts.ask, inp) == BridgeAsked(None, "resource_not_offered")
    await with_source(resource_id=rig.resource, agent_id=str(uuid.uuid4()))  # another organisation's, or none
    assert await env.run(rig.acts.ask, inp) == BridgeAsked(None, "agent_revoked")
    await with_source(agent_id=str(rig.agent), adapter="files")
    assert await env.run(rig.acts.sync.begin, inp) == BeginResult(False, "failed", "connector_unknown")
    with pytest.raises(ApplicationError, match="no reader") as err:
        await env.run(rig.acts.ask, inp)
    assert err.value.type == SYNC_REFUSED
    await with_source(adapter="tally")
    async with rig.control.state.db.platform_tx() as s:
        await s.execute(
            update(BridgeAgent)
            .where(BridgeAgent.id == rig.agent)
            .values(status="revoked", revoked_at=datetime.now(UTC))
        )
    assert await env.run(rig.acts.ask, inp) == BridgeAsked(None, "agent_revoked")


async def test_dcs_gives_a_job_up_and_says_why(rig: Rig) -> None:
    env = ActivityEnvironment()
    job = await rig.asked(await rig.run())
    await rig.admin.execute(
        "UPDATE bridge_job SET send_by = now() - interval '1 minute' WHERE id = $1", uuid.UUID(job.job_id)
    )
    await rig.as_relay(
        "UPDATE bridge_agent SET last_seen_at = now() - interval '23 hours' WHERE id = $1", rig.agent
    )
    assert await env.run(rig.acts.wait, job) == BridgeAnswer("failed", "agent_offline")
    row = await rig.job(job.job_id)
    assert (row.status, row.reason) == ("cancelled", "agent_offline")
    assert await env.run(rig.acts.wait, job) == BridgeAnswer(
        "failed", "agent_offline"
    )  # a retry says the same


async def test_a_machines_own_end_is_the_runs(rig: Rig) -> None:
    env = ActivityEnvironment()
    for outcome, reason, want in (
        (pb.JOB_OUTCOME_FAILED, pb.JOB_REASON_UNREACHABLE, BridgeAnswer("failed", "unreachable")),
        (
            pb.JOB_OUTCOME_CANCELLED,
            pb.JOB_REASON_UNSPECIFIED,
            BridgeAnswer("cancelled", "stopped_on_computer"),
        ),
        (pb.JOB_OUTCOME_UNCHANGED, pb.JOB_REASON_UNSPECIFIED, BridgeAnswer("unchanged", None)),
    ):
        job = await rig.asked(await rig.run())
        await rig.answer(job.job_id, pb.JobFinished(outcome=outcome, reason=reason), [])
        assert await env.run(rig.acts.wait, job) == want
    assert await env.run(rig.acts.commit, job) == CommitResult(0)  # nothing new to remember


async def test_a_run_that_ends_first_ends_its_job(rig: Rig) -> None:
    job = await rig.asked(await rig.run())
    assert await ActivityEnvironment().run(rig.acts.drop, job) == 0
    row = await rig.job(job.job_id)
    assert (row.status, row.reason) == ("cancelled", "run_ended")


async def test_an_answer_that_is_not_what_it_says_makes_no_files(rig: Rig) -> None:
    env = ActivityEnvironment()

    async def collected(finished: pb.JobFinished, pieces: Pieces, lost: int | None = None) -> BridgeCollected:
        job = await rig.asked(await rig.run())
        await rig.answer(job.job_id, finished, pieces)
        if lost is not None:
            rig.s3.delete_object(Bucket=BUCKET, Key=rig.key(job.job_id, 1, lost))
        found: BridgeCollected = await env.run(rig.acts.collect, job)
        return found

    broken = BridgeCollected([], "broken_answer")
    good = answered((pb.TALLY_MASTER_LEDGERS, LEDGERS))
    assert len((await collected(*good)).files) == 1
    assert await collected(*good, lost=2) == broken  # a piece is gone
    finished, pieces = answered((pb.TALLY_MASTER_LEDGERS, LEDGERS))
    finished.parts[0].sha256 = b"x" * 32
    assert await collected(finished, pieces) == broken
    twice = answered((pb.TALLY_MASTER_LEDGERS, b"<A/>"), (pb.TALLY_MASTER_LEDGERS, b"<A/>"))
    assert await collected(*twice) == broken  # one file twice; two reports of a kind the bundle refuses
    job = await rig.asked(await rig.run())
    other = BridgeJobInput(replace(job.sync, sync_run_id=str(uuid.uuid4())), job.job_id)
    with pytest.raises(ApplicationError, match="not this run's"):
        await env.run(rig.acts.collect, other)
