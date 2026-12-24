"""Paired computers across organisations (P5-T8d, ADR-0170) on a real Control DB: staff see every one by state, version
and release, never the names its owner gave; ending a pairing needs a reason, is final, audited in the organisation's
own chain and told to the people who manage its sources."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from control_api.models import AuditEvent, BridgeAgent, Membership, Notification
from control_api.realtime import org_channel
from control_api.testing import seed_agent

pytestmark = pytest.mark.integration

FLEET = "/v1/admin/bridge/agents"
RESOURCES = [
    {"id": str(uuid.uuid4()), "adapter": "tally", "label": "Accounts", "state": "ready", "engine": None},
    {"id": str(uuid.uuid4()), "adapter": "files", "label": "Daily exports", "state": "ready", "engine": None},
    {"id": str(uuid.uuid4()), "adapter": "files", "label": "Old exports", "state": "ready", "engine": None},
]


def staff(control: Any, role: str = "staff_ops") -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-fleet", [role], mfa=True))
    return headers


async def signed_up(control: Any, name: str) -> dict[str, Any]:
    token, o = await control.signup(f"{name} {uuid.uuid4().hex[:6]}", "IN")
    return {
        "id": o["id"],
        "tenant": o["tenant_id"],
        "name": o["name"],
        "headers": control.auth(token, o["id"]),
    }


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    return await signed_up(control, "Arjun Traders")


async def fleet(control: Any, role: str = "staff_ops", **params: Any) -> dict[str, Any]:
    r = await control.client.get(FLEET, params=params, headers=staff(control, role))
    assert r.status_code == 200, r.text
    found: dict[str, Any] = r.json()
    return found


async def ids(control: Any, org: dict[str, Any], **params: Any) -> set[str]:
    return {a["id"] for a in (await fleet(control, org_id=org["id"], **params))["items"]}


async def revoke(control: Any, agent: Any, body: Any = None, role: str = "staff_ops") -> Any:
    return await control.client.post(
        f"{FLEET}/{agent}/revoke", json=body or {"reason": "lost"}, headers=staff(control, role)
    )


async def test_staff_see_every_computer_and_none_of_its_owners_names(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    other = await signed_up(control, "Northwind Fitness")
    now = datetime.now(UTC)
    mine = await seed_agent(cluster, org["id"], hostname="PRIYA-LAPTOP", resources=RESOURCES)
    theirs = await seed_agent(
        cluster, other["id"], os="linux", update_version="1.1.0", update_phase="rolled_back", update_at=now
    )
    for role in ("staff_support", "staff_ops"):
        found = {a["id"]: a for a in (await fleet(control, role, limit=200))["items"]}
        assert {str(mine), str(theirs)} <= set(found)
    agent = found[str(mine)]
    assert (agent["org_id"], agent["tenant_id"], agent["org_name"]) == (org["id"], org["tenant"], org["name"])
    assert (agent["os"], agent["architecture"], agent["version"]) == ("windows", "amd64", "1.0.0")
    assert (agent["state"], agent["adapters"], agent["update"]) == ("online", {"tally": 1, "files": 2}, None)
    update = found[str(theirs)]["update"]
    assert (update["version"], update["phase"]) == ("1.1.0", "rolled_back")

    text = (await control.client.get(FLEET, params={"org_id": org["id"]}, headers=staff(control))).text
    for theirs_alone in ("PRIYA-LAPTOP", "hostname", "Accounts", "Daily exports", "label"):
        assert theirs_alone not in text


async def test_each_computer_has_one_state_and_the_totals_are_the_whole_fleets(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    now, version = datetime.now(UTC), f"3.{uuid.uuid4().int % 10000}.0"
    before = (await fleet(control))["states"]
    agents = {
        "online": await seed_agent(cluster, org["id"], version=version),
        "paused": await seed_agent(cluster, org["id"], paused=True, version=version),
        "offline": await seed_agent(
            cluster, org["id"], paused=True, last_seen_at=now - timedelta(minutes=10)
        ),
        "overdue": await seed_agent(cluster, org["id"], last_seen_at=now - timedelta(hours=25)),
    }
    for state, agent in agents.items():
        found = await fleet(control, org_id=org["id"], state=state)
        assert [(a["id"], a["state"]) for a in found["items"]] == [(str(agent), state)]
        assert found["states"] == {name: before[name] + 1 for name in before}  # whatever the filters
        assert {"version": version, "agents": 2} in found["versions"]

    # a revoked one is no part of it
    assert (await revoke(control, agents["paused"])).status_code == 204
    after = await fleet(control, org_id=org["id"])
    assert after["states"] == {**{name: before[name] + 1 for name in before}, "paused": before["paused"]}
    assert str(agents["paused"]) not in {a["id"] for a in after["items"]}


async def test_the_fleet_is_filtered_and_read_a_page_at_a_time(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    now = datetime.now(UTC)
    offer = {"update_version": "7.1.0", "update_at": now}
    plain = str(await seed_agent(cluster, org["id"]))
    waiting = str(await seed_agent(cluster, org["id"], update_phase="waiting", **offer))
    failed = str(await seed_agent(cluster, org["id"], version="7.0.0", update_phase="refused_hash", **offer))
    assert await ids(control, org) == {plain, waiting, failed}
    assert await ids(control, org, version="7.0.0") == {failed}
    assert await ids(control, org, offered="7.1.0") == {waiting, failed}
    assert await ids(control, org, offered="7.1.0", phase="refused_hash") == {failed}
    assert await ids(control, org, offered="7.2.0") == set()
    named = await fleet(control, q=org["name"].upper())
    assert {a["id"] for a in named["items"]} == {plain, waiting, failed}
    assert await ids(control, org, q="nobody is called this") == set()

    seen, cursor = [], None
    while True:
        page = await fleet(control, org_id=org["id"], limit=1, **({"cursor": cursor} if cursor else {}))
        seen += [a["id"] for a in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted([plain, waiting, failed])  # each once

    for wrong in ({"state": "asleep"}, {"phase": "almost"}, {"limit": 0}, {"cursor": "x"}):
        r = await control.client.get(FLEET, params=wrong, headers=staff(control))
        assert r.status_code == 422, wrong


async def test_staff_end_a_pairing_and_the_organisation_hears_why(
    control: Any, cluster: Any, org: dict[str, Any]
) -> None:
    agent = await seed_agent(cluster, org["id"])
    assert (await revoke(control, agent, role="staff_support")).status_code == 403
    for wrong in ({"reason": "because"}, {"reason": "lost", "note": "x"}, {"why": "lost"}):
        assert (await revoke(control, agent, wrong)).status_code == 422
    r = await revoke(control, agent)
    assert (r.status_code, r.content) == (204, b"")

    me = uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        row = await s.get_one(BridgeAgent, agent)
        assert (row.status, row.revoked_by) == ("revoked", None) and row.revoked_at is not None
        (event,) = await s.scalars(
            select(AuditEvent).where(AuditEvent.org_id == me, AuditEvent.action == "bridge.agent_revoked")
        )
        notes = (
            await s.execute(
                select(Notification.payload, Membership.role)
                .join(Membership, Membership.user_id == Notification.user_id)
                .where(
                    Notification.org_id == me,
                    Membership.org_id == me,
                    Notification.type == "bridge.revoked",
                )
            )
        ).all()
    assert (event.actor_type, event.target_id) == ("staff", str(agent))
    assert event.details == {"hostname": "ACCOUNTS-PC", "reason": "lost"}
    ((note, role),) = notes
    assert role == "owner" and note["link"] == "/sources/bridge" and note["agent_id"] == str(agent)
    assert "ACCOUNTS-PC, because it was reported lost or stolen" in note["message"]
    assert (org_channel(org["tenant"]), {"type": "bridge.agent", "agent_id": str(agent)}) in (
        control.state.publisher.events
    )
    assert (await control.client.get("/v1/bridge/agents", headers=org["headers"])).json() == []

    assert (await revoke(control, agent)).status_code == 404  # already
    assert (await revoke(control, uuid.uuid4())).status_code == 404
