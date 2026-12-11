"""``POST /v1/tps/replay`` (P2-T13b2c, ADR-0074): a replay, or a restore and a replay, started for the caller's
organisation and not waited for, with who asked in the audit chain.

Temporal stands in as ``InlineWorkflows``, which records what was started. The replay itself is tested with the
transform worker (``transform_worker/tests``) and, with another tenant's version and batch, in the isolation suite.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from control_api.models import AuditEvent
from control_api.pipeline import REQUESTED_ACTION
from dcs_contracts.workflows import REPLAY_WORKFLOW, TRANSFORM_TASK_QUEUE, ReplayInput

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Replaying Co", "IN")
    me = (await control.client.get("/v1/me", headers=control.auth(token))).json()
    return {**org, "token": token, "user_id": me["user"]["id"], "headers": control.auth(token, org["id"])}


async def requested(control: Any, org_id: str) -> list[tuple[str | None, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.target_id, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action == REQUESTED_ACTION)
            .order_by(AuditEvent.id)
        )
    return [(t, d or {}) for t, d in rows.tuples()]


async def test_a_replay_of_the_current_pipeline_is_started(control: Any, org: dict[str, Any]) -> None:
    r = await control.client.post("/v1/tps/replay", json={}, headers=org["headers"])
    assert r.status_code == 202, r.text
    body = r.json()
    workflow, arg, workflow_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue, workflow_id) == (REPLAY_WORKFLOW, TRANSFORM_TASK_QUEUE, body["workflow_id"])
    assert workflow_id.startswith(f"wf:replay:{org['tenant_id']}:")
    # the org, tenant and person come from the caller's membership
    assert arg == ReplayInput(org["id"], org["tenant_id"], f"user:{org['user_id']}", None, None)
    assert body == {"workflow_id": workflow_id, "tps_version": None}
    assert (await requested(control, org["id"]))[-1] == (
        "current",
        {"from_batch": None, "workflow_id": workflow_id},
    )


async def test_a_restore_from_a_batch_on(control: Any, org: dict[str, Any]) -> None:
    batch = str(uuid.uuid4())
    r = await control.client.post(
        "/v1/tps/replay", json={"tps_version": "1.0.3", "from_batch": batch}, headers=org["headers"]
    )
    assert r.status_code == 202, r.text
    _, arg, workflow_id, _ = control.state.workflows.started[-1]
    assert arg == ReplayInput(org["id"], org["tenant_id"], f"user:{org['user_id']}", "1.0.3", batch)
    assert r.json() == {"workflow_id": workflow_id, "tps_version": "1.0.3"}
    assert (await requested(control, org["id"]))[-1] == (
        "1.0.3",
        {"from_batch": batch, "workflow_id": workflow_id},
    )
    again = await control.client.post("/v1/tps/replay", json={"tps_version": "1.0.3"}, headers=org["headers"])
    assert again.json()["workflow_id"] != workflow_id  # each request is its own replay; the lock orders them


async def test_the_request_is_checked_first(control: Any, org: dict[str, Any]) -> None:
    before = len(control.state.workflows.started)
    for body in (
        {"tps_version": "latest"},
        {"tps_version": "1.0"},
        {"from_batch": "batch-1"},
        {"tps_version": "1.0.0", "actor": "rules:x"},  # not the caller's to say
    ):
        r = await control.client.post("/v1/tps/replay", json=body, headers=org["headers"])
        assert r.status_code == 422, (body, r.text)
    assert len(control.state.workflows.started) == before


@pytest.mark.parametrize(("role", "allowed"), [("data_manager", True), ("analyst", False), ("viewer", False)])
async def test_who_replays(control: Any, org: dict[str, Any], role: str, allowed: bool) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    before = len(control.state.workflows.started)
    r = await control.client.post("/v1/tps/replay", json={}, headers=control.auth(token, org["id"]))
    assert r.status_code == (202 if allowed else 403), r.text
    assert len(control.state.workflows.started) == before + (1 if allowed else 0)
