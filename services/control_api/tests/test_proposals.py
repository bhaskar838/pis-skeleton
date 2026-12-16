"""``POST /v1/proposals/{proposal_id}/decisions`` (P3-T8c1, ADR-0106): a decision runs as ``ProposalDecisionWorkflow``
on queue ``results``, which the API waits for, then is audited.

Temporal stands in as ``InlineWorkflows``: each test gives the workflow its answer. What the tool runner does with the
decision (the governance rules, the tenant's rows) is tested with the runner (``tool_runner/tests/test_proposals.py``)
and, against another organisation's proposal, in the isolation suite.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from control_api.models import AuditEvent
from control_api.proposals import decision_id
from dcs_contracts.workflows import (
    PROPOSAL_DECISION_WORKFLOW,
    RESULTS_TASK_QUEUE,
    ProposalDecisionInput,
    ProposalDecisionResult,
)

pytestmark = pytest.mark.integration


class Answers:
    """The workflow's stand-in: records what it was asked and answers ``result`` (none: unavailable)."""

    def __init__(self) -> None:
        self.asked: list[ProposalDecisionInput] = []
        self.result: ProposalDecisionResult | None = None

    async def __call__(self, inp: ProposalDecisionInput) -> ProposalDecisionResult:
        self.asked.append(inp)
        assert self.result is not None
        return self.result


@pytest.fixture
def answers(control: Any) -> Iterator[Answers]:
    stand_in = Answers()
    control.state.workflows.handlers[PROPOSAL_DECISION_WORKFLOW] = stand_in
    yield stand_in
    control.state.workflows.handlers.pop(PROPOSAL_DECISION_WORKFLOW, None)


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Proposals Deciding Co", "IN")
    return org | {"token": token, "headers": control.auth(token, org["id"])}


async def member(control: Any, org: dict[str, Any], role: str) -> tuple[dict[str, str], str]:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    return control.auth(token, org["id"]), email


async def post(
    control: Any, headers: dict[str, str], proposal: str, body: dict[str, Any], **extra: str
) -> Any:
    return await control.client.post(
        f"/v1/proposals/{proposal}/decisions", json=body, headers=headers | extra
    )


async def audited(control: Any, org: dict[str, Any], proposal: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.target_id == proposal)
            .order_by(AuditEvent.id)
        )
    return [(a, dict(d)) for a, d in rows.tuples()]


async def test_a_decision_is_the_workers_and_is_audited_without_its_words(
    control: Any, org: dict[str, Any], answers: Answers
) -> None:
    proposal = str(uuid.uuid4())
    answers.result = ProposalDecisionResult("decided", "approved", 2, 1, 1, "run_" + "a" * 32, "ref.action")
    r = await post(control, org["headers"], proposal, {"decision": "approve", "comment": "Sharma pays late."})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "proposal_id": proposal,
        "decision": "approve",
        "status": "approved",
        "governance_level": 2,
        "approvals": 1,
        "approvals_needed": 1,
    }
    (inp,) = answers.asked
    assert (inp.org_id, inp.tenant_id, inp.proposal_id, inp.decision) == (
        org["id"],
        org["tenant_id"],
        proposal,
        "approve",
    )
    assert (inp.basic, inp.elevated, inp.comment) == (True, True, "Sharma pays late.")
    workflow, _, wf_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (PROPOSAL_DECISION_WORKFLOW, RESULTS_TASK_QUEUE)
    assert wf_id == f"wf:proposal-decision:{org['tenant_id']}:{uuid.UUID(inp.decision_id).hex}"
    assert await audited(control, org, proposal) == [
        (
            "action_proposal.approved",
            {
                "governance_level": 2,
                "status": "approved",
                "approvals": 1,
                "run_id": "run_" + "a" * 32,
                "tool_id": "ref.action",
            },
        )
    ]


async def test_the_same_key_makes_the_same_decision(
    control: Any, org: dict[str, Any], answers: Answers
) -> None:
    proposal = str(uuid.uuid4())
    answers.result = ProposalDecisionResult("decided", "open", 4, 1, 2, "run_" + "b" * 32, "ref.action")
    for _ in range(2):
        r = await post(
            control, org["headers"], proposal, {"decision": "approve"}, **{"Idempotency-Key": "decide-key-1"}
        )
        assert r.status_code == 200 and r.json()["approvals_needed"] == 2
    first, second = answers.asked
    assert first.decision_id == second.decision_id
    unkeyed = await post(control, org["headers"], proposal, {"decision": "approve"})
    assert unkeyed.status_code == 200 and answers.asked[-1].decision_id != first.decision_id
    assert decision_id(uuid.uuid4(), uuid.UUID(proposal), "decide-key-1") != uuid.UUID(
        first.decision_id
    )  # per person


@pytest.mark.parametrize(
    ("outcome", "status", "code", "slug"),
    [
        ("not_found", "", 404, None),
        ("forbidden", "open", 403, None),
        ("closed", "rejected", 409, "proposal-closed"),
        ("expired", "expired", 409, "proposal-expired"),
        ("approved_already", "open", 409, "proposal-second-approver"),
    ],
)
async def test_each_refusal_in_words_and_nothing_audited(
    control: Any,
    org: dict[str, Any],
    answers: Answers,
    outcome: str,
    status: str,
    code: int,
    slug: str | None,
) -> None:
    proposal = str(uuid.uuid4())
    answers.result = ProposalDecisionResult(outcome, status, 3)
    r = await post(control, org["headers"], proposal, {"decision": "reject"})
    assert r.status_code == code, r.text
    if slug is not None:
        assert r.json()["type"].endswith(f"/{slug}")
    assert await audited(control, org, proposal) == []


async def test_no_worker_is_a_503_and_bad_bodies_never_reach_it(
    control: Any, org: dict[str, Any], answers: Answers
) -> None:
    answers.result = None
    control.state.workflows.handlers.pop(PROPOSAL_DECISION_WORKFLOW)
    r = await post(control, org["headers"], str(uuid.uuid4()), {"decision": "approve"})
    assert r.status_code == 503 and r.json()["type"].endswith("/decision-unavailable")
    control.state.workflows.handlers[PROPOSAL_DECISION_WORKFLOW] = answers
    for body in (
        {"decision": "execute"},
        {"decision": "comment"},
        {"decision": "comment", "comment": "   "},
        {"decision": "approve", "comment": "x" * 2001},
    ):
        bad = await post(control, org["headers"], str(uuid.uuid4()), body)
        assert bad.status_code == 422, body
    assert (await post(control, org["headers"], "not-a-uuid", {"decision": "approve"})).status_code == 422
    assert answers.asked == []


@pytest.mark.parametrize(("role", "basic", "elevated"), [("analyst", True, False), ("admin", True, True)])
async def test_the_worker_hears_what_the_person_may_decide(
    control: Any, org: dict[str, Any], answers: Answers, role: str, basic: bool, elevated: bool
) -> None:
    headers, _ = await member(control, org, role)
    answers.result = ProposalDecisionResult("decided", "open", 3, 0, 1, "run_" + "c" * 32, "ref.action")
    r = await post(
        control, headers, str(uuid.uuid4()), {"decision": "comment", "comment": "Who checks this?"}
    )
    assert r.status_code == 200, r.text
    assert (answers.asked[-1].basic, answers.asked[-1].elevated) == (basic, elevated)


@pytest.mark.parametrize("role", ["viewer", "data_manager", "billing"])
async def test_people_who_cannot_decide_never_reach_the_worker(
    control: Any, org: dict[str, Any], answers: Answers, role: str
) -> None:
    headers, _ = await member(control, org, role)
    r = await post(control, headers, str(uuid.uuid4()), {"decision": "comment", "comment": "Hello"})
    assert r.status_code == 403
    assert answers.asked == []
