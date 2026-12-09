"""``POST /v1/mappings/{spec_id}/decision`` (P2-T8b1, ADR-0063): the decision runs as a workflow the API waits for.

Temporal stands in as ``InlineWorkflows``: each test gives the decision workflow its answer. What the mapping
worker does with the decision is tested with the worker (``mapping_worker/tests``) and, against another tenant's
version, in the isolation suite.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from dcs_contracts.workflows import (
    MAPPING_DECISION_WORKFLOW,
    MAPPING_TASK_QUEUE,
    DecisionInput,
    DecisionResult,
)

pytestmark = pytest.mark.integration


class Answers:
    """The decision workflow's stand-in: records what it was asked and answers ``result`` (none: unavailable)."""

    def __init__(self) -> None:
        self.asked: list[DecisionInput] = []
        self.result: DecisionResult | None = None

    async def __call__(self, inp: DecisionInput) -> DecisionResult:
        self.asked.append(inp)
        assert self.result is not None
        return DecisionResult(inp.spec_id, self.result.outcome, self.result.status, self.result.dataset_id, 1)


@pytest.fixture
def answers(control: Any) -> Iterator[Answers]:
    stand_in = Answers()
    control.state.workflows.handlers[MAPPING_DECISION_WORKFLOW] = stand_in
    yield stand_in
    control.state.workflows.handlers.pop(MAPPING_DECISION_WORKFLOW, None)


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Deciding Co", "IN")
    me = (await control.client.get("/v1/me", headers=control.auth(token))).json()
    return {**org, "token": token, "user_id": me["user"]["id"], "headers": control.auth(token, org["id"])}


async def decide(control: Any, headers: dict[str, str], spec_id: str, decision: str = "accept") -> Any:
    return await control.client.post(
        f"/v1/mappings/{spec_id}/decision", json={"decision": decision}, headers=headers
    )


@pytest.mark.parametrize(("decision", "status"), [("accept", "ACCEPTED"), ("reject", "REJECTED")])
async def test_a_decision_is_recorded_by_the_workflow(
    control: Any, org: dict[str, Any], answers: Answers, decision: str, status: str
) -> None:
    spec_id, dataset_id = str(uuid.uuid4()), str(uuid.uuid4())
    answers.result = DecisionResult("", "decided", status, dataset_id)
    r = await decide(control, org["headers"], spec_id, decision)
    assert r.status_code == 200, r.text
    assert r.json() == {"spec_id": spec_id, "dataset_id": dataset_id, "version": 1, "status": status}
    # The org, tenant and person come from the caller's membership, never from the request.
    assert answers.asked == [DecisionInput(org["id"], org["tenant_id"], spec_id, decision, org["user_id"])]
    workflow, _, workflow_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (MAPPING_DECISION_WORKFLOW, MAPPING_TASK_QUEUE)
    assert workflow_id.startswith(f"wf:mapping-decision:{org['tenant_id']}:{spec_id}.")


@pytest.mark.parametrize(
    ("outcome", "status", "code", "slug"),
    [
        ("not_found", "", 404, "not-found"),
        ("not_decidable", "ACCEPTED", 409, "mapping-not-decidable"),
        ("live_version", "DRAFT", 409, "mapping-live-version"),
    ],
)
async def test_what_cannot_be_decided(
    control: Any, org: dict[str, Any], answers: Answers, outcome: str, status: str, code: int, slug: str
) -> None:
    answers.result = DecisionResult("", outcome, status, str(uuid.uuid4()))
    r = await decide(control, org["headers"], str(uuid.uuid4()))
    assert r.status_code == code, r.text
    assert r.json()["type"].endswith(slug)
    if outcome == "not_decidable":
        assert "This version is ACCEPTED" in r.json()["detail"]


async def test_without_a_mapping_worker_nothing_is_decided(control: Any, org: dict[str, Any]) -> None:
    r = await decide(control, org["headers"], str(uuid.uuid4()))
    assert r.status_code == 503 and r.json()["type"].endswith("decision-unavailable")


async def test_the_request_is_checked_first(control: Any, org: dict[str, Any], answers: Answers) -> None:
    for spec, body in (("not-a-uuid", {"decision": "accept"}), (str(uuid.uuid4()), {"decision": "maybe"})):
        r = await control.client.post(f"/v1/mappings/{spec}/decision", json=body, headers=org["headers"])
        assert r.status_code == 422
    assert answers.asked == []


@pytest.mark.parametrize("role", ["analyst", "viewer"])
async def test_only_approvers_decide(control: Any, org: dict[str, Any], answers: Answers, role: str) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    r = await decide(control, control.auth(token, org["id"]), str(uuid.uuid4()))
    assert r.status_code == 403 and answers.asked == []
