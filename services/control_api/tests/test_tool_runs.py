"""Starting a tool run (P3-T8a1, ADR-0089) on a real Control DB: the version it runs, the entitlement (P3-T6b,
ADR-0094), the parameters checked against the manifest's params_schema without echoing a value, the workflow started
on queue ``tools`` with the caller's organisation, tenant and person, idempotency, the audit chain, who may run."""

from __future__ import annotations

import copy
import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from control_api import oci_testing as ot
from control_api import quota
from control_api.audit import Actor
from control_api.models import AuditEvent, ToolVersion
from control_api.testing import publish, seed_activation
from control_api.tool_runs import REQUESTED_ACTION, params_problems, run_id_for
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import TOOL_RUN_WORKFLOW, TOOLS_TASK_QUEUE, ToolRunInput

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = json.loads((ROOT / "contracts" / "examples" / "tool_manifest.v1.json").read_text(encoding="utf-8"))
RUN_ID = re.compile(r"^run_[0-9a-f]{32}$")


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Running Co", "IN")
    me = (await control.client.get("/v1/me", headers=control.auth(token))).json()
    return {**org, "token": token, "user_id": me["user"]["id"], "headers": control.auth(token, org["id"])}


@pytest.fixture(scope="module")
async def tool(control: Any, org: dict[str, Any]) -> str:
    """A tool with versions 1.0.0, 1.1.0 and 1.2.0-rc.1, published as staff publish them, and 1.1.1, imported only
    (ADR-0112); the organisation's toolkit has it, pinned to 1.1."""
    tool_id = f"t{uuid.uuid4().hex[:10]}.revenue"
    fake = ot.FakeRegistry()
    staff = control.auth(control.tokens.staff("staff_ops-runs", ["staff_ops"], mfa=True))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control.state, "tool_registry_transport", fake.transport())
        for version in ("1.0.0", "1.1.0", "1.2.0-rc.1", "1.1.1"):
            doc = copy.deepcopy(EXAMPLE) | {"id": tool_id, "version": version}
            digest = fake.add(f"tools/{tool_id}", ot.tool_image(doc))
            r = await control.client.post(
                "/v1/admin/registry/tools",
                json={"repository": f"tools/{tool_id}", "digest": digest},
                headers=staff,
            )
            assert r.status_code in (200, 201), r.text
    for version in ("1.0.0", "1.1.0", "1.2.0-rc.1"):
        await publish(control, tool_id, version)
    await seed_activation(control.state.db, org["id"], tool_id, "1.1")
    return tool_id


async def pin(control: Any, org: dict[str, Any], tool_id: str, version: str, status: str = "active") -> None:
    """The activation changed, and its cached entitlements forgotten, as the activation route does (ADR-0094)."""
    await seed_activation(control.state.db, org["id"], tool_id, version, status=status)
    await control.state.entitlements.forget(TenantContext(uuid.UUID(org["id"]), org["tenant_id"]))


async def set_status(control: Any, tool_id: str, version: str, status: str) -> None:
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(ToolVersion)
            .where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
            .values(status=status)
        )


async def requested(control: Any, org_id: str) -> list[tuple[str | None, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.target_id, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action == REQUESTED_ACTION)
            .order_by(AuditEvent.id)
        )
    return [(t, d or {}) for t, d in rows.tuples()]


async def run(control: Any, org: dict[str, Any], tool_id: str, body: Any, **headers: str) -> Any:
    return await control.client.post(f"/v1/tools/{tool_id}/runs", json=body, headers=org["headers"] | headers)


async def test_a_run_is_started_for_the_callers_organisation(
    control: Any, org: dict[str, Any], tool: str
) -> None:
    r = await run(control, org, tool, {"params": {"months": 6}})
    assert r.status_code == 202, r.text
    body = r.json()
    assert RUN_ID.fullmatch(body["run_id"])
    assert body == {"run_id": body["run_id"], "tool_id": tool, "version": "1.1.0", "status": "queued"}
    workflow, arg, workflow_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (TOOL_RUN_WORKFLOW, TOOLS_TASK_QUEUE)
    assert workflow_id == f"wf:tool-run:{org['tenant_id']}:{body['run_id']}"
    assert arg == ToolRunInput(
        org["id"],
        org["tenant_id"],
        body["run_id"],
        tool,
        "1.1.0",
        {"months": 6},
        trigger="manual",
        triggered_by=f"user:{org['user_id']}",
    )
    assert (await requested(control, org["id"]))[-1] == (
        tool,
        {"version": "1.1.0", "run_id": body["run_id"], "trigger": "manual"},
    )
    again = await run(control, org, tool, {})
    assert (
        again.status_code == 202 and again.json()["run_id"] != body["run_id"]
    )  # each request is its own run
    assert control.state.workflows.started[-1][1].params == {}


async def test_the_version_it_runs(control: Any, org: dict[str, Any], tool: str) -> None:
    async def version(body: dict[str, Any]) -> Any:
        r = await run(control, org, tool, body)
        return r.json()["version"] if r.status_code == 202 else r.status_code

    # none named: the pinned minor's newest published release; 1.1.1 is imported only (ADR-0112)
    assert await version({}) == "1.1.0"
    assert await version({"version": "1.1.0"}) == "1.1.0"
    assert await version({"version": "1.1.1"}) == 404  # never published: as good as unknown
    assert await version({"version": "9.9.9"}) == 404
    await pin(control, org, tool, "1.0")
    try:
        assert await version({}) == "1.0.0"
        await set_status(control, tool, "1.0.0", "rejected")
        assert await version({}) == 404  # the pinned minor has no release left
        assert await version({"version": "1.0.0"}) == 404  # a rejected version is as good as unknown
    finally:
        await set_status(control, tool, "1.0.0", "published")
        await pin(control, org, tool, "1.1")
    before = len(control.state.workflows.started)
    unknown = await run(control, org, f"t{uuid.uuid4().hex[:10]}.revenue", {})
    assert unknown.status_code == 404
    for bad in ("Revenue", "revenue", "a.b.c.d.e", "x" * 140):
        assert (await run(control, org, bad, {})).status_code == 422, bad
    assert len(control.state.workflows.started) == before


async def test_runs_the_organisation_is_not_entitled_to(control: Any, org: dict[str, Any], tool: str) -> None:
    # a tool it never activated; it signs up first, as signing up starts its provisioning workflow
    token, other_org = await control.signup("Not Entitled Co", "IN")
    stranger = {**other_org, "headers": control.auth(token, other_org["id"])}
    before = len(control.state.workflows.started)
    audited = len(await requested(control, org["id"]))

    async def refused(who: dict[str, Any], body: dict[str, Any], reason: str) -> None:
        r = await run(control, who, tool, body)
        assert r.status_code == 409, r.text
        assert r.json()["type"].endswith("/not-entitled") and r.json()["reason"] == reason, r.text

    for other in ("1.0.0", "1.2.0-rc.1"):  # another minor; a pre-release is never in a pin
        await refused(org, {"version": other}, "outside_pin")
    await pin(control, org, tool, "1.1", status="paused")
    try:
        await refused(org, {}, "paused")
        await refused(org, {"version": "1.1.0"}, "paused")
    finally:
        await pin(control, org, tool, "1.1")
    await refused(stranger, {}, "not_activated")
    await refused(stranger, {"version": "1.1.0"}, "not_activated")
    actor = Actor.system("test")
    await control.state.config.set(quota.QUOTA, 0, actor=actor)  # no sandbox minutes this month (ADR-0104)
    try:
        await refused(org, {}, "minutes_spent")
        await refused(stranger, {}, "not_activated")  # the toolkit's reason first
    finally:
        await control.state.config.reset(quota.QUOTA, actor=actor)
    assert len(control.state.workflows.started) == before  # nothing started and nothing audited
    assert len(await requested(control, org["id"])) == audited
    assert await requested(control, other_org["id"]) == []
    assert (await run(control, org, tool, {})).status_code == 202  # active again, at once


async def test_parameters_are_checked_without_echoing_them(
    control: Any, org: dict[str, Any], tool: str
) -> None:
    before = len(control.state.workflows.started)
    secret = "4111-1111-1111-1111"
    cases: list[tuple[Any, list[str]]] = [
        ({"months": 0}, ["/params/months: minimum"]),
        ({"months": secret}, ["/params/months: type"]),
        ({"months": 6, secret: 1}, ["/params: additionalProperties"]),
        ({"months": 6, "note": "x" * 17_000}, ["/params: larger than 16384 bytes"]),
    ]
    for params, errors in cases:
        r = await run(control, org, tool, {"params": params})
        assert r.status_code == 422, r.text
        problem = r.json()
        assert problem["type"].endswith("/invalid-params") and problem["errors"] == errors
        assert secret not in r.text
    for body in ({"params": [1]}, {"params": {}, "trigger": "schedule"}, {"version": "1"}):
        assert (await run(control, org, tool, body)).status_code == 422, body
    assert len(control.state.workflows.started) == before
    assert not [d for _, d in await requested(control, org["id"]) if secret in json.dumps(d)]


def test_a_schema_that_cannot_be_used_refuses_every_run() -> None:
    dangling = {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}}
    assert params_problems({"params_schema": dangling}, {"a": 1}) == [
        "/params: the tool's params_schema cannot be used"
    ]
    assert params_problems({"params_schema": {"type": "object"}}, {"anything": [1, 2]}) == []
    many = {"type": "object", "properties": {f"p{i}": {"type": "integer"} for i in range(30)}}
    found = params_problems({"params_schema": many}, {f"p{i}": "x" for i in range(30)})
    assert len(found) == 20 and all(re.fullmatch(r"/params/p\d+: type", f) for f in found)


async def test_an_idempotency_key_starts_one_run(control: Any, org: dict[str, Any], tool: str) -> None:
    before = len(control.state.workflows.started)
    key = f"run-{uuid.uuid4().hex}"
    first = await run(control, org, tool, {"params": {"months": 3}}, **{"Idempotency-Key": key})
    second = await run(control, org, tool, {"params": {"months": 3}}, **{"Idempotency-Key": key})
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert first.json()["run_id"] == run_id_for(uuid.UUID(org["id"]), tool, key)
    assert len(control.state.workflows.started) == before + 1
    other = await run(control, org, tool, {}, **{"Idempotency-Key": f"run-{uuid.uuid4().hex}"})
    assert other.json()["run_id"] != first.json()["run_id"]
    bad = await run(control, org, tool, {}, **{"Idempotency-Key": "short"})
    assert bad.status_code == 400
    assert len(control.state.workflows.started) == before + 2


@pytest.mark.parametrize(
    ("role", "allowed"),
    [("admin", True), ("analyst", True), ("data_manager", False), ("viewer", False), ("billing", False)],
)
async def test_who_runs(control: Any, org: dict[str, Any], tool: str, role: str, allowed: bool) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    before = len(control.state.workflows.started)
    r = await control.client.post(f"/v1/tools/{tool}/runs", json={}, headers=control.auth(token, org["id"]))
    assert r.status_code == (202 if allowed else 403), r.text
    assert len(control.state.workflows.started) == before + (1 if allowed else 0)
    if allowed:
        assert control.state.workflows.started[-1][1].triggered_by.startswith("user:")


async def test_strangers_start_nothing(control: Any, org: dict[str, Any], tool: str) -> None:
    before = len(control.state.workflows.started)
    token, _ = await control.user(mfa=True)
    r = await control.client.post(f"/v1/tools/{tool}/runs", json={}, headers=control.auth(token, org["id"]))
    assert r.status_code == 404  # not a member: the organisation is not found
    assert (await control.client.post(f"/v1/tools/{tool}/runs", json={})).status_code == 401
    assert len(control.state.workflows.started) == before
