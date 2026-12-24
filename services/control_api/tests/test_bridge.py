"""The Bridge's routes and sweep (P5-T3b, ADR-0158) on a real Control DB: a pairing code is shown once and kept as an
HMAC; agents are listed as the relay left them; revoking one is final, audited and told to the relay at once; the sweep
moves the relay's events into the audit log, tells people about an agent gone for a day once per episode, and deletes
what is old."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import func, insert, select
from temporalio import activity
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from control_api import bridge
from control_api.audit import Actor
from control_api.mailer import MemoryMailer
from control_api.models import (
    AuditEvent,
    BridgeAgent,
    BridgeEvent,
    BridgeJob,
    BridgePairing,
    Membership,
    Notification,
)
from control_api.realtime import MemoryPublisher, org_channel
from control_api.testing import BRIDGE_PAIRING_KEY, seed_agent, seed_bridge_job
from control_api.workflows.definitions import WORKFLOWS
from control_api.workflows.inputs import BRIDGE_SWEEP_ACTIVITY, BRIDGE_SWEEP_WORKFLOW, BridgeSwept

pytestmark = pytest.mark.integration

TALLY = {"id": str(uuid.uuid4()), "adapter": "tally", "label": "Accounts", "state": "ready", "engine": None}
ERP = {
    "id": str(uuid.uuid4()),
    "adapter": "sql",
    "label": "Old billing",
    "state": "unauthorized",
    "engine": "mssql",
}


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup(f"Arjun Traders {uuid.uuid4().hex[:6]}", "IN")
    return {"id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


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
def acts(control: Any) -> bridge.BridgeActivities:
    return bridge.BridgeActivities(control.state.db, control.state.config, MemoryPublisher(), MemoryMailer())


async def relay(cluster: Any) -> asyncpg.Connection:
    return await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )


async def audited(control: Any, org: dict[str, Any], action: str) -> list[AuditEvent]:
    async with control.state.db.platform_tx() as s:
        rows = await s.scalars(
            select(AuditEvent)
            .where(AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == action)
            .order_by(AuditEvent.id)
        )
        return list(rows.all())


async def agent_row(control: Any, agent_id: uuid.UUID) -> BridgeAgent:
    async with control.state.db.platform_tx() as s:
        found: BridgeAgent = (await s.scalars(select(BridgeAgent).where(BridgeAgent.id == agent_id))).one()
        return found


# ----------------------------------------------------------------------------------------------- pairing codes
async def test_a_code_is_shown_once_and_kept_as_an_hmac(
    control: Any, org: dict[str, Any], panel: Any
) -> None:
    await panel("wheels.bridge_pairing_minutes", 20)
    before = datetime.now(UTC)
    r = await control.client.post("/v1/bridge/pairing-codes", headers=org["headers"])
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    made = r.json()
    expires = datetime.fromisoformat(made["expires_at"])
    assert timedelta(minutes=20) <= expires - before < timedelta(minutes=21)

    async with control.state.db.platform_tx() as s:
        row = (await s.scalars(select(BridgePairing).where(BridgePairing.id == uuid.UUID(made["id"])))).one()
    assert str(row.org_id) == org["id"] and row.used_at is None and row.agent_id is None
    assert row.code_hmac == bridge.code_hmac(BRIDGE_PAIRING_KEY.encode(), made["code"])
    (event,) = await audited(control, org, "bridge.pairing_code_created")
    assert event.target_id == made["id"] and made["code"] not in json.dumps(event.details)


async def test_an_organisation_has_only_so_many_codes_waiting(
    control: Any, org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "MAX_OPEN", 3)
    answers = await asyncio.gather(
        *(control.client.post("/v1/bridge/pairing-codes", headers=org["headers"]) for _ in range(5))
    )
    assert sorted(r.status_code for r in answers) == [201, 201, 201, 409, 409]
    refused = next(r for r in answers if r.status_code == 409)
    assert refused.json()["type"].endswith("too-many-pairing-codes")
    codes = [r.json()["code"] for r in answers if r.status_code == 201]
    assert len(set(codes)) == 3


async def test_only_people_who_connect_sources_pair_and_revoke(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    from control_api.testing import unique_email

    agent = await seed_agent(cluster, org["id"])
    email = unique_email("analyst")
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": "analyst"}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    mail = next(m for m in reversed(control.state.mailer.sent) if m.to == email)
    invite = mail.text.split("/invite/")[1].split()[0]
    token = control.tokens.customer(f"sub-{email}", email, mfa=True)
    joined = await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    assert joined.status_code == 200, joined.text
    theirs = control.auth(token, org["id"])
    assert (await control.client.post("/v1/bridge/pairing-codes", headers=theirs)).status_code == 403
    assert (await control.client.delete(f"/v1/bridge/agents/{agent}", headers=theirs)).status_code == 403
    assert (await control.client.get("/v1/bridge/agents", headers=theirs)).status_code == 403


# ------------------------------------------------------------------------------------------------------ agents
async def test_agents_are_listed_as_the_relay_left_them(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    assert (await control.client.get("/v1/bridge/agents", headers=org["headers"])).json() == []
    now = datetime.now(UTC)
    first = await seed_agent(cluster, org["id"], resources=[TALLY, ERP], paired_at=now - timedelta(days=2))
    second = await seed_agent(
        cluster,
        org["id"],
        hostname="till-01",
        os="linux",
        architecture="arm64",
        os_version="",
        paired_at=now - timedelta(days=1),
        last_seen_at=now - timedelta(minutes=10),
        paused=True,
    )
    r = await control.client.get("/v1/bridge/agents", headers=org["headers"])
    assert r.status_code == 200, r.text
    one, two = r.json()
    assert (one["id"], one["hostname"], one["online"], one["paused"]) == (
        str(first),
        "ACCOUNTS-PC",
        True,
        False,
    )
    assert (one["overdue"], two["overdue"]) == (False, False)  # ten minutes is not a day
    assert one["resources"] == [{**TALLY, "source_id": None}, {**ERP, "source_id": None}]
    assert (two["id"], two["os"], two["online"], two["paused"]) == (str(second), "linux", False, True)
    assert not any("fingerprint" in k or "connection" in k for k in one)


async def test_revoking_is_final_audited_and_told_to_the_relay_at_once(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    agent = await seed_agent(cluster, org["id"])
    listening = await relay(cluster)
    heard: asyncio.Queue[str] = asyncio.Queue()
    try:
        await listening.add_listener("dcs_bridge", lambda *a: heard.put_nowait(a[3]))
        r = await control.client.delete(f"/v1/bridge/agents/{agent}", headers=org["headers"])
        assert r.status_code == 204, r.text
        assert await asyncio.wait_for(heard.get(), 5) == str(agent)
    finally:
        await listening.close()
    row = await agent_row(control, agent)
    assert row.status == "revoked" and row.revoked_at is not None and row.revoked_by is not None
    (event,) = await audited(control, org, "bridge.agent_revoked")
    assert (event.target_id, event.details) == (str(agent), {"hostname": "ACCOUNTS-PC"})
    assert (org_channel(org["tenant"]), {"type": "bridge.agent", "agent_id": str(agent)}) in (
        control.state.publisher.events
    )
    assert (await control.client.get("/v1/bridge/agents", headers=org["headers"])).json() == []
    again = await control.client.delete(f"/v1/bridge/agents/{agent}", headers=org["headers"])
    assert again.status_code == 404


# --------------------------------------------------------------------------------------------------- the sweep
async def test_the_sweep_moves_the_relays_events_into_the_audit_log(
    control: Any, cluster: Any, org: dict[str, Any], acts: bridge.BridgeActivities
) -> None:
    agent = await seed_agent(cluster, org["id"])
    conn = await relay(cluster)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.org_id', $1, true)", org["id"])
            for kind, ip, details in (
                ("paired", "203.0.113.7", {"hostname": "ACCOUNTS-PC", "version": "1.0.0"}),
                ("certificate_renewed", None, {}),
            ):
                await conn.execute(
                    "INSERT INTO bridge_event (org_id, agent_id, kind, ip, details) VALUES ($1, $2, $3, $4, $5)",
                    uuid.UUID(org["id"]),
                    agent,
                    kind,
                    ip,
                    json.dumps(details),
                )
    finally:
        await conn.close()
    swept = await ActivityEnvironment().run(acts.sweep)
    assert swept.audited >= 2
    (paired,) = await audited(control, org, "bridge.agent_paired")
    assert (paired.actor_type, paired.actor_id, str(paired.ip)) == ("system", "bridge-relay", "203.0.113.7")
    assert paired.details["hostname"] == "ACCOUNTS-PC" and "at" in paired.details
    assert len(await audited(control, org, "bridge.certificate_renewed")) == 1
    publisher: MemoryPublisher = acts.publisher  # type: ignore[assignment]
    assert (
        org_channel(org["tenant"]),
        {"type": "bridge.agent", "agent_id": str(agent)},
    ) in publisher.events
    async with control.state.db.platform_tx() as s:
        left = await s.scalar(
            select(func.count()).select_from(BridgeEvent).where(BridgeEvent.agent_id == agent)
        )
    assert left == 0
    assert (await ActivityEnvironment().run(acts.sweep)).audited == 0


async def told(control: Any, org: dict[str, Any]) -> list[dict[str, Any]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.scalars(
            select(Notification.payload)
            .join(Membership, Membership.user_id == Notification.user_id)
            .where(
                Notification.org_id == uuid.UUID(org["id"]),
                Membership.org_id == uuid.UUID(org["id"]),
                Notification.type == bridge.OFFLINE_NOTIFICATION,
            )
        )
        return list(rows.all())


async def heard_at(cluster: Any, org: dict[str, Any], agent: uuid.UUID, at: datetime) -> None:
    conn = await relay(cluster)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.org_id', $1, true)", org["id"])
            await conn.execute("UPDATE bridge_agent SET last_seen_at = $2 WHERE id = $1", agent, at)
    finally:
        await conn.close()


async def test_people_are_told_once_when_an_agent_is_gone_for_a_day(
    control: Any, cluster: Any, org: dict[str, Any], acts: bridge.BridgeActivities, panel: Any
) -> None:
    now = datetime.now(UTC)
    gone = await seed_agent(cluster, org["id"], hostname="TILL", last_seen_at=now - timedelta(hours=25))
    await seed_agent(cluster, org["id"], last_seen_at=now - timedelta(hours=23))  # offline, not for a day yet
    revoked = await seed_agent(cluster, org["id"], last_seen_at=now - timedelta(days=9))
    r = await control.client.delete(f"/v1/bridge/agents/{revoked}", headers=org["headers"])
    assert r.status_code == 204

    assert (await ActivityEnvironment().run(acts.sweep)).offline >= 1
    (note,) = await told(control, org)
    assert note["agent_id"] == str(gone) and note["link"] == "/sources/bridge"
    assert "TILL" in note["message"] and "more than 24 hours" in note["message"]
    await ActivityEnvironment().run(acts.sweep)
    assert len(await told(control, org)) == 1  # the same episode

    await heard_at(cluster, org, gone, datetime.now(UTC))
    await ActivityEnvironment().run(acts.sweep)
    assert (await agent_row(control, gone)).offline_notified_at is None
    await heard_at(cluster, org, gone, now - timedelta(hours=30))  # gone again: a new episode
    await ActivityEnvironment().run(acts.sweep)
    assert len(await told(control, org)) == 2

    await panel("wheels.bridge_offline_notify_hours", 1)  # the panel's figure
    await ActivityEnvironment().run(acts.sweep)
    assert len(await told(control, org)) == 3


async def test_the_sweep_deletes_old_codes_and_counts(
    control: Any, cluster: Any, org: dict[str, Any], acts: bridge.BridgeActivities
) -> None:
    now, me = datetime.now(UTC), uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        user = await s.scalar(select(Membership.user_id).where(Membership.org_id == me))
        ids = [uuid.uuid4(), uuid.uuid4()]
        for i, age in zip(ids, (timedelta(days=8), timedelta(days=6)), strict=True):
            await s.execute(
                insert(BridgePairing).values(
                    id=i, org_id=me, created_by=user, code_hmac=uuid.uuid4().bytes * 2, expires_at=now - age
                )
            )
    conn = await relay(cluster)
    address = uuid.uuid4().bytes * 2
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            for hours in (3, 0):
                await conn.execute(
                    "INSERT INTO bridge_pairing_try (address_hmac, hour, tries) VALUES ($1, $2, 4)",
                    address,
                    now - timedelta(hours=hours),
                )
        await ActivityEnvironment().run(acts.sweep)
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            counts = await conn.fetchval(
                "SELECT count(*) FROM bridge_pairing_try WHERE address_hmac = $1", address
            )
    finally:
        await conn.close()
    assert counts == 1
    async with control.state.db.platform_tx() as s:
        left = (await s.scalars(select(BridgePairing.id).where(BridgePairing.org_id == me))).all()
    assert list(left) == [ids[1]]


async def test_the_sweep_deletes_old_jobs(
    control: Any, cluster: Any, org: dict[str, Any], acts: bridge.BridgeActivities
) -> None:
    now, agent = datetime.now(UTC), await seed_agent(cluster, org["id"])

    async def job(age: timedelta, **values: Any) -> uuid.UUID:
        made = now - age
        ends = {"send_by": made + timedelta(hours=12), "deadline": made + timedelta(hours=36), **values}
        return await seed_bridge_job(cluster, org["id"], agent, created_at=made, **ends)

    old = await job(timedelta(days=31))  # never sent: its machine was away
    kept = [
        await job(timedelta(days=29)),
        await job(timedelta(days=31), send_by=now, deadline=now + timedelta(hours=1)),
    ]
    await ActivityEnvironment().run(acts.sweep)
    async with control.state.db.platform_tx() as s:
        left = set(await s.scalars(select(BridgeJob.id).where(BridgeJob.agent_id == agent)))
    assert old not in left and left == set(kept)


async def test_the_sweeps_workflow_runs_its_activity() -> None:
    environment = await WorkflowEnvironment.start_time_skipping()
    try:

        @activity.defn(name=BRIDGE_SWEEP_ACTIVITY)
        async def sweep() -> BridgeSwept:
            return BridgeSwept(2, 1)

        queue = f"q-{uuid.uuid4().hex[:8]}"
        async with Worker(environment.client, task_queue=queue, workflows=WORKFLOWS, activities=[sweep]):
            result = await environment.client.execute_workflow(
                BRIDGE_SWEEP_WORKFLOW,
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=BridgeSwept,
            )
        assert result == BridgeSwept(2, 1)
    finally:
        await environment.shutdown()
