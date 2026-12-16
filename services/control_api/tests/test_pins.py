"""``PUT`` and ``DELETE /v1/insights/{insight_id}/pin`` (P3-T8c2, ADR-0107): a pin runs as ``InsightPinWorkflow`` on
queue ``results``, which the API waits for; a change is audited, a repeat is not.

Temporal stands in as ``InlineWorkflows``: each test gives the workflow its answer. What the tool runner writes is
tested with the runner (``tool_runner/tests/test_pins.py``) and, against another organisation's insight, in the
isolation suite.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from control_api.models import AuditEvent
from dcs_contracts.workflows import (
    INSIGHT_PIN_WORKFLOW,
    RESULTS_TASK_QUEUE,
    InsightPinInput,
    InsightPinResult,
)

pytestmark = pytest.mark.integration

RUN = "run_" + "a" * 32


class Answers:
    """The workflow's stand-in: records what it was asked and answers ``result`` (none: unavailable)."""

    def __init__(self) -> None:
        self.asked: list[InsightPinInput] = []
        self.result: InsightPinResult | None = None

    async def __call__(self, inp: InsightPinInput) -> InsightPinResult:
        self.asked.append(inp)
        assert self.result is not None
        return self.result


@pytest.fixture
def answers(control: Any) -> Iterator[Answers]:
    stand_in = Answers()
    control.state.workflows.handlers[INSIGHT_PIN_WORKFLOW] = stand_in
    yield stand_in
    control.state.workflows.handlers.pop(INSIGHT_PIN_WORKFLOW, None)


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Pinning Co", "IN")
    return org | {"token": token, "headers": control.auth(token, org["id"])}


async def audited(control: Any, org: dict[str, Any], insight: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.target_id == insight)
            .order_by(AuditEvent.id)
        )
    return [(a, dict(d)) for a, d in rows.tuples()]


async def test_pinning_and_unpinning_are_the_workers_and_each_change_is_audited(
    control: Any, org: dict[str, Any], answers: Answers
) -> None:
    insight = str(uuid.uuid4())
    url = f"/v1/insights/{insight}/pin"
    answers.result = InsightPinResult("pinned", RUN, "ref.echo")
    r = await control.client.put(url, headers=org["headers"])
    assert r.status_code == 200, r.text
    assert r.json() == {"insight_id": insight, "pinned": True, "changed": True}
    (inp,) = answers.asked
    assert (inp.org_id, inp.tenant_id, inp.insight_id, inp.pinned) == (
        org["id"],
        org["tenant_id"],
        insight,
        True,
    )
    workflow, _, wf_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (INSIGHT_PIN_WORKFLOW, RESULTS_TASK_QUEUE)
    assert wf_id.startswith(f"wf:insight-pin:{org['tenant_id']}:")

    answers.result = InsightPinResult("unchanged", RUN, "ref.echo")
    again = await control.client.put(url, headers=org["headers"])
    assert again.json() == {"insight_id": insight, "pinned": True, "changed": False}

    answers.result = InsightPinResult("unpinned", RUN, "ref.echo")
    off = await control.client.delete(url, headers=org["headers"])
    assert off.status_code == 200 and off.json() == {"insight_id": insight, "pinned": False, "changed": True}
    assert answers.asked[-1].pinned is False
    details = {"run_id": RUN, "tool_id": "ref.echo"}
    assert await audited(control, org, insight) == [
        ("insight.pinned", details),
        ("insight.unpinned", details),
    ]


async def test_not_found_unavailable_and_bad_ids(control: Any, org: dict[str, Any], answers: Answers) -> None:
    insight = str(uuid.uuid4())
    answers.result = InsightPinResult("not_found")
    assert (
        await control.client.put(f"/v1/insights/{insight}/pin", headers=org["headers"])
    ).status_code == 404
    control.state.workflows.handlers.pop(INSIGHT_PIN_WORKFLOW)
    r = await control.client.delete(f"/v1/insights/{insight}/pin", headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/pin-unavailable")
    control.state.workflows.handlers[INSIGHT_PIN_WORKFLOW] = answers
    assert (
        await control.client.put("/v1/insights/not-a-uuid/pin", headers=org["headers"])
    ).status_code == 422
    assert await audited(control, org, insight) == []


@pytest.mark.parametrize(
    ("role", "status"),
    [("admin", 200), ("data_manager", 200), ("analyst", 200), ("viewer", 403), ("billing", 403)],
)
async def test_who_pins(control: Any, org: dict[str, Any], answers: Answers, role: str, status: int) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    answers.result = InsightPinResult("pinned", RUN, "ref.echo")
    r = await control.client.put(f"/v1/insights/{uuid.uuid4()}/pin", headers=control.auth(token, org["id"]))
    assert r.status_code == status, f"{role} → {r.status_code}"
    if status == 403:
        assert answers.asked == []
