"""Tally companies as sources (P5-T8b, ADR-0164) on a real Control DB: asking a paired machine which companies are open
in Tally, making one a source, reading it on another machine, syncing it by hand and by schedule, and who may do and
see what; and folders as sources (P5-T5d, ADR-0168). The machine is a stand-in: the job's row is written by the acquire
worker's login and answered by the relay's. No log line or audit detail holds a company's name."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import insert, select, update
from temporalio.testing import ActivityEnvironment

from control_api import source_schedules as ss
from control_api.audit import Actor
from control_api.mailer import MemoryMailer
from control_api.models import AuditEvent, Source, SyncRun
from control_api.realtime import MemoryPublisher
from control_api.testing import FakeSchedules, seed_agent, seed_bridge_job
from control_api.workflows.inputs import (
    ScheduledSync,
    ScheduledSyncInput,
    SourceSchedulesInput,
    sync_schedule_id,
)
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    HOLD_MINUTES,
    LIST_COMPANIES_WORKFLOW,
    SYNC_SOURCE_WORKFLOW,
    ListCompaniesInput,
    ListCompaniesResult,
    SyncSourceInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

TALLY = {"id": str(uuid.uuid4()), "adapter": "tally", "label": "Tally", "state": "ready", "engine": None}
ERP = {"id": str(uuid.uuid4()), "adapter": "sql", "label": "Billing", "state": "ready", "engine": "mssql"}
FOLDER = {
    "id": str(uuid.uuid4()),
    "adapter": "files",
    "label": "Busy exports",
    "state": "ready",
    "engine": None,
}
LEDGERS = {"id": str(uuid.uuid4()), "adapter": "odbc", "label": "Ledgers", "state": "ready", "engine": None}
REPORTS = {**FOLDER, "id": str(uuid.uuid4()), "adapter": "report_spool", "label": "Printed"}
BOOKS = {"guid": "3f1a9c52-0000-4000-8000-0000000000a1", "name": "Meenakshi Silks 2024-26"}
SHOP = {"guid": "3f1a9c52-0000-4000-8000-0000000000b2", "name": "Meenakshi Retail"}


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup(f"Silk House {uuid.uuid4().hex[:6]}", "IN")
    return {"id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


@pytest.fixture
async def agent(cluster: Any, org: dict[str, Any]) -> uuid.UUID:
    return await seed_agent(cluster, org["id"], resources=[TALLY, ERP, LEDGERS, FOLDER, REPORTS])


@pytest.fixture(autouse=True)
def fresh(control: Any) -> None:
    control.state.workflows.started.clear()
    control.state.workflows.signalled.clear()
    control.state.workflows.handlers.pop(LIST_COMPANIES_WORKFLOW, None)


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


@pytest.fixture
def acts(control: Any) -> ss.SourceScheduleActivities:
    fake = FakeSchedules()
    return ss.SourceScheduleActivities(
        control.state.db, control.state.config, MemoryPublisher(), MemoryMailer(), client=lambda: fake
    )


async def as_relay(cluster: Any, org_id: str, sql: str, *args: Any) -> None:
    conn = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)
            assert await conn.execute(sql, *args) == "UPDATE 1"
    finally:
        await conn.close()


def answering(cluster: Any, *companies: tuple[dict[str, str], str]) -> Callable[[Any], Awaitable[Any]]:
    """The acquire worker and the machine: a job, answered with these companies."""

    async def handler(inp: ListCompaniesInput) -> ListCompaniesResult:
        job = await seed_bridge_job(
            cluster, inp.org_id, uuid.UUID(inp.agent_id), resource_id=uuid.UUID(inp.resource_id)
        )
        done = pb.JobFinished(job_id=str(job), attempt=1, outcome=pb.JOB_OUTCOME_SUCCEEDED)
        done.tally_companies.SetInParent()
        for ref, since in companies:
            done.tally_companies.companies.add(company=pb.TallyCompanyRef(**ref), books_from=since)
        await as_relay(
            cluster,
            inp.org_id,
            "UPDATE bridge_job SET status = 'sent', attempt = 1, sent_at = now() WHERE id = $1",
            job,
        )
        await as_relay(
            cluster,
            inp.org_id,
            "UPDATE bridge_job SET status = 'finished', finished_at = now(), outcome = 'succeeded', result = $2 "
            "WHERE id = $1",
            job,
            done.SerializeToString(),
        )
        return ListCompaniesResult(str(job))

    return handler


def body(agent: uuid.UUID, **over: Any) -> dict[str, Any]:
    return {
        "channel": "bridge",
        "name": "Silks books",
        "agent_id": str(agent),
        "resource_id": TALLY["id"],
        "company": BOOKS,
    } | over


async def post(control: Any, org: dict[str, Any], sent: dict[str, Any]) -> Any:
    return await control.client.post("/v1/sources", json=sent, headers=org["headers"])


async def made(control: Any, org: dict[str, Any], agent: uuid.UUID, **over: Any) -> dict[str, Any]:
    r = await post(control, org, body(agent, **over))
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


async def config_of(control: Any, source_id: str) -> dict[str, Any]:
    async with control.state.db.platform_tx() as s:
        found = await s.scalar(select(Source.config).where(Source.id == uuid.UUID(source_id)))
    return dict(found)


async def runs_of(control: Any, source_id: str) -> list[SyncRun]:
    async with control.state.db.platform_tx() as s:
        return list(await s.scalars(select(SyncRun).where(SyncRun.source_id == uuid.UUID(source_id))))


async def end_runs(control: Any, source_id: str) -> None:
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(SyncRun)
            .where(SyncRun.source_id == uuid.UUID(source_id))
            .values(status="succeeded", finished_at=datetime.now(UTC))
        )


async def audited(control: Any, org: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(
                AuditEvent.org_id == uuid.UUID(org["id"]),
                AuditEvent.action.like("source.%") | (AuditEvent.action == "bridge.companies_listed"),
            )
            .order_by(AuditEvent.id)
        )
    return [(a, d or {}) for a, d in rows.tuples()]


async def member(control: Any, o: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites", json={"email": email, "role": role}, headers=o["headers"]
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    r = await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    assert r.status_code == 200, r.text
    return control.auth(token, o["id"])  # type: ignore[no-any-return]


# ------------------------------------------------------------------------------------- which companies are open
async def ask(control: Any, org: dict[str, Any], agent: Any, resource: str = TALLY["id"]) -> Any:  # type: ignore[assignment]
    return await control.client.post(
        f"/v1/bridge/agents/{agent}/companies", json={"resource_id": resource}, headers=org["headers"]
    )


async def test_the_companies_open_on_a_machine_are_listed(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    wf = control.state.workflows
    wf.handlers[LIST_COMPANIES_WORKFLOW] = answering(cluster, (BOOKS, "2024-04-01"), (SHOP, ""))
    reading = await made(control, org, agent, company=SHOP)
    r = await ask(control, org, agent)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "companies": [
            {**BOOKS, "books_from": "2024-04-01", "source_id": None},
            {**SHOP, "books_from": None, "source_id": reading["id"]},
        ],
        "reason": None,
        "looking": False,
    }
    ((_, inp, wf_id, queue),) = [s for s in wf.started if s[0] == LIST_COMPANIES_WORKFLOW]
    assert inp == ListCompaniesInput(org["id"], org["tenant"], str(agent), TALLY["id"])
    # one question at a time for a Tally, whoever asks: the ID is the machine's and the resource's
    assert wf_id == f"wf:companies:{org['tenant']}:{agent}.{TALLY['id']}" and queue == ACQUIRE_TASK_QUEUE
    trail = await audited(control, org)
    assert trail[-1] == ("bridge.companies_listed", {"companies": 2, "reason": None, "looking": False})
    kept = json.dumps(trail) + caplog.text
    assert BOOKS["name"] not in kept and SHOP["name"] not in kept


async def test_a_machine_that_cannot_answer_says_why(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    wf = control.state.workflows
    nobody = {"companies": [], "reason": None, "looking": False}
    r = await ask(control, org, agent)  # the acquire worker is away
    assert r.status_code == 503 and r.json()["type"].endswith("/companies-unavailable")

    async def still(_: Any) -> None:
        return None

    async def failed(_: Any) -> ListCompaniesResult:
        return ListCompaniesResult(None, "unreachable")

    wf.handlers[LIST_COMPANIES_WORKFLOW] = still
    assert (await ask(control, org, agent)).json() == nobody | {"looking": True}
    wf.handlers[LIST_COMPANIES_WORKFLOW] = failed
    assert (await ask(control, org, agent)).json() == nobody | {"reason": "unreachable"}

    asked = len(wf.started)  # one that is off or paused is not asked
    paused = await seed_agent(cluster, org["id"], resources=[TALLY], paused=True)
    away = await seed_agent(
        cluster, org["id"], resources=[TALLY], last_seen_at=datetime.now(UTC) - timedelta(hours=1)
    )
    assert (await ask(control, org, paused)).json() == nobody | {"reason": "agent_paused"}
    assert (await ask(control, org, away)).json() == nobody | {"reason": "agent_offline"}
    assert len(wf.started) == asked


async def test_only_a_tally_its_owner_offers_is_asked(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    for machine, resource in (
        (agent, ERP["id"]),
        (agent, str(uuid.uuid4())),
        (uuid.uuid4(), TALLY["id"]),
    ):
        assert (await ask(control, org, machine, str(resource))).status_code == 404
    revoked = await seed_agent(cluster, org["id"], resources=[TALLY])
    await control.client.delete(f"/v1/bridge/agents/{revoked}", headers=org["headers"])
    assert (await ask(control, org, revoked)).status_code == 404


# ------------------------------------------------------------------------------------------- a company as a source
async def test_a_company_becomes_a_source(
    control: Any, org: dict[str, Any], agent: uuid.UUID, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    src = await made(control, org, agent, from_day="2024-04-01")
    assert (src["channel"], src["status"], src["api"], src["database"]) == ("bridge", "active", None, None)
    assert src["bridge"] == {
        "adapter": "tally",
        "agent_id": str(agent),
        "resource_id": TALLY["id"],
        "company": BOOKS,
        "from_day": "2024-04-01",
        "engine": None,
        "tables": None,
        "machine": {
            "hostname": "ACCOUNTS-PC",
            "label": "Tally",
            "online": True,
            "paused": False,
            "state": "ready",
        },
    }
    assert src["schedule"]["every_minutes"] == src["schedule"]["default_minutes"] == 1440
    assert src["freshness"]["state"] == "unknown" and src["freshness"]["slo_minutes"] == 2880
    # as acquire_worker.bridge and acquire_worker.tally read it
    assert await config_of(control, src["id"]) == {
        "adapter": "tally",
        "agent_id": str(agent),
        "resource_id": TALLY["id"],
        "settings": {"company": BOOKS, "from_day": "2024-04-01", "year_starts": 4},
    }
    trail = await audited(control, org)
    assert trail == [
        ("source.created", {"channel": "bridge", "adapter": "tally", "agent_id": str(agent)}),
    ]
    assert BOOKS["name"] not in json.dumps(trail) + caplog.text
    assert [s[0] for s in control.state.workflows.signalled][-1] == ss.SOURCE_SCHEDULES_WORKFLOW
    (listed,) = (await control.client.get("/v1/sources?channel=bridge", headers=org["headers"])).json()
    assert listed == src


async def test_the_years_begin_as_the_business_says(
    control: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    r = await control.client.patch(
        f"/v1/orgs/{org['id']}/profile",
        json={"business_profile": {"fiscal_year_start": "01-01", "timezone": "Asia/Dubai"}},
        headers=org["headers"],
    )
    assert r.status_code == 200, r.text
    src = await made(control, org, agent)
    settings = (await config_of(control, src["id"]))["settings"]
    assert settings == {"company": BOOKS, "year_starts": 1}
    assert src["bridge"]["from_day"] is None


async def test_an_access_file_needs_a_release_that_reads_one(
    control: Any, org: dict[str, Any], agent: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def shipped(session: Any, connector: str) -> bool:
        return connector != "odbc"  # the acquire worker recorded none

    monkeypatch.setattr(ss, "shipped", shipped)
    r = await post(control, org, body(agent, resource_id=LEDGERS["id"], company=None))
    assert r.status_code == 422, r.text
    assert r.json()["errors"] == ["/resource_id: not a kind of database this release reads"]


async def test_what_is_refused(control: Any, org: dict[str, Any], agent: uuid.UUID) -> None:
    elsewhere = str(uuid.uuid4())
    for over, errors in (
        ({"agent_id": elsewhere}, ["/agent_id: not one of the paired computers"]),
        ({"resource_id": elsewhere}, ["/resource_id: not something that computer lets DCS read"]),
        ({"resource_id": ERP["id"]}, ["/company: only a Tally has one"]),
        (  # an engine whose connector this release does not ship
            {"resource_id": ERP["id"], "company": None},
            ["/resource_id: not a kind of database this release reads"],
        ),
        ({"company": None}, ["/company: choose one of the companies open there"]),
        ({"resource_id": FOLDER["id"]}, ["/company: only a Tally has one"]),
        (
            {"resource_id": FOLDER["id"], "company": None, "from_day": "2024-04-01"},
            ["/from_day: only a Tally has one"],
        ),
    ):
        r = await post(control, org, body(agent, **over))
        assert r.status_code == 422 and r.json()["errors"] == errors, r.text
    ahead = datetime.now(UTC).date() + timedelta(days=3)
    for over in (
        {"from_day": "1989-12-31"},
        {"from_day": ahead.isoformat()},
        {"company": {"guid": "", "name": "x"}},
        {"company": {**BOOKS, "path": "C:\\Tally"}},
        {"name": "  "},
        {"credentials": {"password": "x"}},
        {"settings": {"host": "10.0.0.1"}},
    ):
        assert (await post(control, org, body(agent, **over))).status_code == 422, over
    token, unsigned = await control.signup("Unsigned Silks", "IN", consent=False)
    r = await control.client.post(
        "/v1/sources", json=body(agent), headers=control.auth(token, unsigned["id"])
    )
    assert r.status_code == 409 and r.json()["type"].endswith("/consent-required")


async def test_a_company_is_read_once_however_often_it_is_asked_for(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    laptop = await seed_agent(cluster, org["id"], resources=[TALLY], hostname="LAPTOP")
    answers = await asyncio.gather(
        *(
            post(control, org, body(m, name=f"Books {i}"))
            for i, m in enumerate((agent, laptop, agent, laptop))
        )
    )
    assert sorted(r.status_code for r in answers) == [201, 409, 409, 409]
    (kept,) = [r.json()["id"] for r in answers if r.status_code == 201]
    for r in answers:
        if r.status_code == 409:
            assert r.json()["type"].endswith("/company-already-read") and r.json()["source_id"] == kept
    r = await post(control, org, body(agent, company=SHOP, name="Books 0"))
    r2 = await post(control, org, body(agent, company=SHOP, name="books 0"))
    assert {r.status_code, r2.status_code} <= {201, 409} and 409 in (r.status_code, r2.status_code)


# ------------------------------------------------------------------------------------------- a folder as a source
async def folder(control: Any, org: dict[str, Any], agent: uuid.UUID, **over: Any) -> dict[str, Any]:
    return await made(control, org, agent, company=None, **{"resource_id": FOLDER["id"], **over})


async def test_a_folder_becomes_a_source(
    control: Any, org: dict[str, Any], agent: uuid.UUID, acts: ss.SourceScheduleActivities
) -> None:
    src = await folder(control, org, agent, name="Busy")
    assert src["bridge"] == {
        "adapter": "files",
        "agent_id": str(agent),
        "resource_id": FOLDER["id"],
        "company": None,
        "from_day": None,
        "engine": None,
        "tables": None,
        "machine": {
            "hostname": "ACCOUNTS-PC",
            "label": "Busy exports",
            "online": True,
            "paused": False,
            "state": "ready",
        },
    }
    assert src["schedule"]["every_minutes"] == src["schedule"]["default_minutes"] == 60  # looked at by day
    # as acquire_worker.bridge reads it: which files, only the machine knows
    assert await config_of(control, src["id"]) == {
        "adapter": "files",
        "agent_id": str(agent),
        "resource_id": FOLDER["id"],
        "settings": {},
    }
    async with control.state.db.platform_tx() as s:
        kept = await s.scalar(select(Source.catalog_id).where(Source.id == uuid.UUID(src["id"])))
    assert kept is None
    assert (await audited(control, org))[-1] == (
        "source.created",
        {"channel": "bridge", "adapter": "files", "agent_id": str(agent)},
    )
    run, tally = ActivityEnvironment().run, await made(control, org, agent)
    await run(acts.sync, SourceSchedulesInput(org["id"], org["tenant"]))
    (machine,) = (await control.client.get("/v1/bridge/agents", headers=org["headers"])).json()
    read_by = {r["id"]: r["source_id"] for r in machine["resources"]}
    assert read_by.pop(FOLDER["id"]) == src["id"] and set(read_by.values()) == {
        None
    }  # a Tally's are its companies
    every = {
        k: acts._client().schedules[sync_schedule_id(org["tenant"], one["id"])].spec.intervals[0].every
        for k, one in (("folder", src), ("tally", tally))
    }
    assert every == {"folder": timedelta(hours=1), "tally": timedelta(days=1)}
    fired = await run(acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], src["id"]))
    (queued,) = await runs_of(control, src["id"])
    assert str(queued.id) == fired.sync_run_id and queued.stats == {HOLD_MINUTES: 0}


async def test_a_folder_is_read_once_and_may_be_another(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    src = await folder(control, org, agent, name="Busy")
    again = await post(control, org, body(agent, company=None, resource_id=FOLDER["id"], name="Twice"))
    assert again.status_code == 409 and again.json()["type"].endswith("/folder-already-read")
    assert again.json()["source_id"] == src["id"]
    other = {**FOLDER, "id": str(uuid.uuid4()), "label": "New exports"}
    new_pc = await seed_agent(cluster, org["id"], resources=[other], hostname="NEW-PC")
    second = await folder(control, org, new_pc, name="New", resource_id=other["id"])

    there = {"agent_id": str(new_pc), "resource_id": other["id"]}
    r = await patch(control, org, src, {"bridge": there})
    assert r.status_code == 409 and r.json()["source_id"] == second["id"], r.text
    assert (await patch(control, org, second, {"bridge": there})).status_code == 200  # as it is
    here = {"agent_id": str(agent), "resource_id": FOLDER["id"]}
    for sent, errors in (
        ({**here, "from_day": "2024-04-01"}, ["/bridge/from_day: only a Tally has one"]),
        (
            {**here, "resource_id": REPORTS["id"]},
            ["/bridge/resource_id: not such a folder that computer lets DCS read"],
        ),
    ):
        r = await patch(control, org, src, {"bridge": sent})
        assert r.status_code == 422 and r.json()["errors"] == errors, r.text
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(second["id"])).values(status="deleted"))
    r = await patch(control, org, src, {"bridge": there})
    assert r.status_code == 200 and r.json()["bridge"]["machine"]["label"] == "New exports", r.text
    assert (await config_of(control, src["id"]))["resource_id"] == other["id"]


# ---------------------------------------------------------------------------------------------------- its changes
async def patch(control: Any, org: dict[str, Any], src: dict[str, Any], sent: dict[str, Any]) -> Any:
    return await control.client.patch(f"/v1/sources/{src['id']}", json=sent, headers=org["headers"])


async def test_another_computer_reads_the_same_company(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    src = await made(control, org, agent, from_day="2024-04-01")
    new_tally = {**TALLY, "id": str(uuid.uuid4()), "state": "unreachable"}
    new_pc = await seed_agent(cluster, org["id"], resources=[new_tally], hostname="NEW-PC")
    await control.client.delete(f"/v1/bridge/agents/{agent}", headers=org["headers"])
    now = (await control.client.get(f"/v1/sources/{src['id']}", headers=org["headers"])).json()
    assert now["bridge"]["machine"] is None and now["status"] == "active"

    where = {"agent_id": str(new_pc), "resource_id": new_tally["id"]}
    r = await patch(control, org, src, {"bridge": where})
    assert r.status_code == 200, r.text
    assert r.json()["bridge"] == {
        "adapter": "tally",
        **where,
        "company": BOOKS,
        "from_day": None,
        "engine": None,
        "tables": None,
        "machine": {
            "hostname": "NEW-PC",
            "label": "Tally",
            "online": True,
            "paused": False,
            "state": "unreachable",
        },
    }
    assert (await config_of(control, src["id"]))["settings"] == {"company": BOOKS, "year_starts": 4}
    assert (await audited(control, org))[-1] == ("source.updated", {"bridge": {"agent_id": str(new_pc)}})
    before = len(await audited(control, org))
    assert (await patch(control, org, src, {"bridge": where})).status_code == 200  # nothing changed
    assert len(await audited(control, org)) == before

    for sent, errors in (
        (
            {"bridge": {**where, "agent_id": str(agent)}},
            ["/bridge/agent_id: not one of the paired computers"],
        ),
        (
            {"bridge": {**where, "resource_id": TALLY["id"]}},
            ["/bridge/resource_id: not a Tally that computer lets DCS read"],
        ),
        ({"settings": {"host": "x"}}, ["/settings: only an API or a database source has settings"]),
        ({"streams": ["ledgers"]}, ["/streams: only an API source has streams"]),
        ({"tables": []}, ["/tables: only a database source has tables"]),
        ({"credentials": {"p": "x"}}, ["/credentials: only an API or a database source has credentials"]),
    ):
        r = await patch(control, org, src, sent)
        assert r.status_code == 422 and r.json()["errors"] == errors, r.text
    # the company is the source: another one is another source
    assert (await patch(control, org, src, {"bridge": {**where, "company": SHOP}})).status_code == 422


async def test_where_a_company_is_read_does_not_change_under_a_sync(
    control: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    src = await made(control, org, agent)
    r = await control.client.post(f"/v1/sources/{src['id']}/sync", json={}, headers=org["headers"])
    assert r.status_code == 202, r.text
    where = {"agent_id": str(agent), "resource_id": TALLY["id"]}
    r = await patch(control, org, src, {"bridge": {**where, "from_day": "2023-04-01"}})
    assert r.status_code == 409 and r.json()["type"].endswith("/sync-running")
    assert (await patch(control, org, src, {"bridge": where})).status_code == 200  # as it is
    await end_runs(control, src["id"])
    r = await patch(control, org, src, {"bridge": {**where, "from_day": "2023-04-01"}})
    assert r.status_code == 200 and r.json()["bridge"]["from_day"] == "2023-04-01"


async def test_its_schedule_name_and_pause_are_any_sources(
    control: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    src = await made(control, org, agent)
    r = await patch(
        control,
        org,
        src,
        {"name": "Silks", "status": "paused", "schedule": {"kind": "custom", "every_minutes": 240}},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["name"], out["status"], out["schedule"]["every_minutes"]) == ("Silks", "paused", 240)
    assert out["schedule"]["paused"] is True and out["freshness"]["state"] == "off"
    r = await patch(control, org, src, {"schedule": {"kind": "custom", "every_minutes": 15}})
    assert r.status_code == 422 and r.json()["errors"] == ["/schedule/every_minutes: at least 60 minutes"]


# -------------------------------------------------------------------------------------------------------- its syncs
async def sync(control: Any, org: dict[str, Any], src: dict[str, Any], **sent: Any) -> Any:
    return await control.client.post(f"/v1/sources/{src['id']}/sync", json=sent, headers=org["headers"])


async def test_a_person_syncs_it_now(control: Any, org: dict[str, Any], agent: uuid.UUID, panel: Any) -> None:
    await panel(ss.CAP_KEY, 1)
    first, second = (
        await made(control, org, agent),
        await made(control, org, agent, company=SHOP, name="Shop"),
    )
    r = await sync(control, org, first)
    assert r.status_code == 202 and r.json()["trigger"] == "manual", r.text
    started = [s for s in control.state.workflows.started if s[0] == SYNC_SOURCE_WORKFLOW]
    wf_id = sync_workflow_id(org["tenant"], first["id"])
    assert started == [
        (
            SYNC_SOURCE_WORKFLOW,
            SyncSourceInput(org["id"], org["tenant"], first["id"], r.json()["id"], []),
            wf_id,
            ACQUIRE_TASK_QUEUE,
        )
    ]
    (run,) = await runs_of(control, first["id"])
    assert run.stats == {}  # a person's: the machine's office hours do not hold it, whatever the panel says
    assert (await sync(control, org, first)).json()["type"].endswith("/sync-running")
    # the machine reads, not DCS: it takes none of the organisation's places
    assert (await sync(control, org, second)).status_code == 202
    async with control.state.db.platform_tx() as s:
        assert await ss.syncs_under_way(s, uuid.UUID(org["id"])) == 0
    await end_runs(control, first["id"])
    assert (await sync(control, org, first, full_refresh=["tally"])).status_code == 202
    await end_runs(control, first["id"])
    r = await sync(control, org, first, full_refresh=["ledgers"])
    assert r.json()["errors"] == ["/full_refresh/0: not one of the source's software"]


async def test_a_source_without_its_computer_is_not_synced(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID, acts: ss.SourceScheduleActivities
) -> None:
    src = await made(control, org, agent)
    fire = ScheduledSyncInput(org["id"], org["tenant"], src["id"])
    run = ActivityEnvironment().run
    await as_relay(cluster, org["id"], "UPDATE bridge_agent SET resources = '[]' WHERE id = $1", agent)
    r = await sync(control, org, src)
    assert r.status_code == 409 and r.json()["type"].endswith("/resource-not-offered")
    assert await run(acts.scheduled_sync, fire) == ScheduledSync(reason="resource_not_offered")
    now = (await control.client.get(f"/v1/sources/{src['id']}", headers=org["headers"])).json()
    assert now["bridge"]["machine"]["state"] is None
    await control.client.delete(f"/v1/bridge/agents/{agent}", headers=org["headers"])
    r = await sync(control, org, src)
    assert r.status_code == 409 and r.json()["type"].endswith("/agent-revoked")
    assert await run(acts.scheduled_sync, fire) == ScheduledSync(reason="agent_revoked")
    assert await runs_of(control, src["id"]) == []


async def test_a_firing_says_how_long_the_office_hours_may_hold_it(
    control: Any, cluster: Any, org: dict[str, Any], acts: ss.SourceScheduleActivities, panel: Any
) -> None:
    await panel(ss.CAP_KEY, 1)
    # one that is off now: it is asked, and read once it is on
    off = await seed_agent(
        cluster, org["id"], resources=[TALLY], last_seen_at=datetime.now(UTC) - timedelta(hours=9)
    )
    src = await made(control, org, off)
    busy = await made(control, org, off, company=SHOP, name="Shop")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(SyncRun).values(
                org_id=uuid.UUID(org["id"]),
                source_id=uuid.UUID(busy["id"]),
                trigger="schedule",
                status="running",
            )
        )
    fire, run = ScheduledSyncInput(org["id"], org["tenant"], src["id"]), ActivityEnvironment().run
    assert (await run(acts.scheduled_sync, fire)).sync_run_id
    (night,) = await runs_of(control, src["id"])
    assert night.trigger == "schedule" and night.stats == {HOLD_MINUTES: 240}
    await end_runs(control, src["id"])
    await patch(control, org, src, {"schedule": {"kind": "custom", "every_minutes": 180}})
    # by day nobody waits for a computer that is off or paused: no run fails for it, and the next firing is soon
    assert await run(acts.scheduled_sync, fire) == ScheduledSync(reason="agent_offline")
    for paused, answer in ((True, ScheduledSync(reason="agent_paused")), (False, None)):
        there = await seed_agent(cluster, org["id"], resources=[TALLY], paused=paused)
        where = {"agent_id": str(there), "resource_id": TALLY["id"]}
        assert (await patch(control, org, src, {"bridge": where})).status_code == 200
        fired = await run(acts.scheduled_sync, fire)
        assert answer is None or fired == answer
    (often,) = [r for r in await runs_of(control, src["id"]) if str(r.id) == fired.sync_run_id]
    assert often.stats == {HOLD_MINUTES: 0}


async def test_its_schedule_fires_at_night_where_the_business_is(
    control: Any, org: dict[str, Any], agent: uuid.UUID, acts: ss.SourceScheduleActivities
) -> None:
    src = await made(control, org, agent)
    fake = acts._client()

    async def fires_at(zone: str) -> int:
        control.state.workflows.signalled.clear()
        r = await control.client.patch(
            f"/v1/orgs/{org['id']}/profile",
            json={"business_profile": {"timezone": zone}},
            headers=org["headers"],
        )
        assert r.status_code == 200, r.text
        asked = [s[1] for s in control.state.workflows.signalled if s[0] == ss.SOURCE_SCHEDULES_WORKFLOW]
        assert asked == [SourceSchedulesInput(org["id"], org["tenant"])]  # a new time zone moves its nights
        await ActivityEnvironment().run(acts.sync, asked[0])
        (every,) = fake.schedules[sync_schedule_id(org["tenant"], src["id"])].spec.intervals
        assert every.every == timedelta(days=1)
        return int(every.offset.total_seconds())

    utc, india = await fires_at("UTC"), await fires_at("Asia/Kolkata")
    assert 3600 <= utc < 5 * 3600
    assert (india + int(5.5 * 3600)) % 86400 == utc


async def test_nothing_of_a_connector_is_done_with_it(
    control: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    src = await made(control, org, agent)
    url = f"/v1/sources/{src['id']}"
    for path, slug in (
        ("/check", "not-a-synced-source"),
        ("/discover", "not-a-synced-source"),
        ("/webhook-secret", "not-an-api-source"),
    ):
        r = await control.client.post(f"{url}{path}", headers=org["headers"])
        assert r.status_code == 409 and r.json()["type"].endswith(f"/{slug}"), r.text
    r = await control.client.get(f"{url}/tables", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/not-a-database")


# ------------------------------------------------------------------------------------------------------------- who
async def test_who_may_ask_a_machine_and_connect_a_company(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    control.state.workflows.handlers[LIST_COMPANIES_WORKFLOW] = answering(cluster, (BOOKS, ""))
    manager, viewer = await member(control, org, "data_manager"), await member(control, org, "viewer")
    ours = {**org, "headers": manager}
    assert (await ask(control, ours, agent)).status_code == 200
    assert (await post(control, ours, body(agent))).status_code == 201
    theirs = {**org, "headers": viewer}
    for r in (await ask(control, theirs, agent), await post(control, theirs, body(agent, company=SHOP))):
        assert r.status_code == 403 and r.json()["permission"] == "sources:write"


async def test_another_organisation_reaches_neither_the_machine_nor_the_company(
    control: Any, cluster: Any, org: dict[str, Any], agent: uuid.UUID
) -> None:
    src = await made(control, org, agent)
    token, other = await control.signup(f"Other Silks {uuid.uuid4().hex[:6]}", "IN")
    stranger = {"id": other["id"], "tenant": other["tenant_id"], "headers": control.auth(token, other["id"])}
    assert (await ask(control, stranger, agent)).status_code == 404
    r = await post(control, stranger, body(agent))
    assert r.status_code == 422 and r.json()["errors"] == ["/agent_id: not one of the paired computers"]
    where = {"agent_id": str(agent), "resource_id": TALLY["id"]}
    assert (await patch(control, stranger, src, {"bridge": where})).status_code == 404
    assert (await sync(control, stranger, src)).status_code == 404
    # their own machine may read a company with the same GUID: a copy of the books is theirs
    own = await seed_agent(cluster, other["id"], resources=[TALLY])
    mine = await made(control, stranger, own)
    r = await patch(control, stranger, mine, {"bridge": where})
    assert r.status_code == 422, r.text
    control.state.workflows.handlers[LIST_COMPANIES_WORKFLOW] = answering(cluster, (BOOKS, ""))
    (seen,) = (await ask(control, stranger, own)).json()["companies"]
    assert seen["source_id"] == mine["id"]
