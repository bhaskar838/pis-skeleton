"""``POST /v1/mappings/{spec_id}/decision`` (P2-T8b1, ADR-0063), ``PUT /v1/mappings/{dataset_id}`` (P2-T13b2,
ADR-0072) and ``POST /v1/mappings/{dataset_id}/dry-run`` (P2-T13b2b, ADR-0073): each runs as a workflow the API
waits for.

Temporal stands in as ``InlineWorkflows``: each test gives the workflow its answer. What the mapping worker does
with the decision or the edit is tested with the worker (``mapping_worker/tests``) and, against another tenant's
version or dataset, in the isolation suite.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from dcs_contracts.workflows import (
    DRY_RUN_TASK_QUEUE,
    MAPPING_DECISION_WORKFLOW,
    MAPPING_EDIT_WORKFLOW,
    MAPPING_TASK_QUEUE,
    MAPPING_TRIAL_WORKFLOW,
    DecisionInput,
    DecisionResult,
    EditInput,
    EditResult,
    TrialInput,
    TrialResult,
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
        r = self.result
        batches = (r.batch_id, r.rebuild_from)
        return DecisionResult(inp.spec_id, r.outcome, r.status, r.dataset_id, 1, r.superseded, *batches)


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
    assert r.json() == {
        "spec_id": spec_id,
        "dataset_id": dataset_id,
        "version": 1,
        "status": status,
        "superseded": None,
        "relinked": False,
    }
    # The org, tenant and person come from the caller's membership, never from the request.
    assert answers.asked == [DecisionInput(org["id"], org["tenant_id"], spec_id, decision, org["user_id"])]
    workflow, _, workflow_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (MAPPING_DECISION_WORKFLOW, MAPPING_TASK_QUEUE)
    assert workflow_id.startswith(f"wf:mapping-decision:{org['tenant_id']}:{spec_id}.")


async def test_an_accepted_version_names_the_one_it_replaced(
    control: Any, org: dict[str, Any], answers: Answers
) -> None:
    live = str(uuid.uuid4())
    answers.result = DecisionResult("", "decided", "ACCEPTED", str(uuid.uuid4()), 2, live, str(uuid.uuid4()))
    r = await decide(control, org["headers"], str(uuid.uuid4()))
    assert r.status_code == 200 and (r.json()["superseded"], r.json()["relinked"]) == (live, False)


async def test_an_acceptance_that_reaches_other_tables_says_so(
    control: Any, org: dict[str, Any], answers: Answers
) -> None:
    """ADR-0193: the rows that refer to this table's are loaded again with it."""
    batches = (str(uuid.uuid4()), str(uuid.uuid4()))
    answers.result = DecisionResult("", "decided", "ACCEPTED", str(uuid.uuid4()), 1, "", *batches)
    r = await decide(control, org["headers"], str(uuid.uuid4()))
    assert r.status_code == 200 and (r.json()["superseded"], r.json()["relinked"]) == (None, True)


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


SPEC: dict[str, Any] = {
    "target_entity": "person",
    "source_pk": 'col("member_id")',
    "fields": {"full_name": {"expr": 'trim(col("name"))'}},
}


class Edits:
    """The edit workflow's stand-in: records what it was asked and answers ``result`` (none: unavailable)."""

    def __init__(self) -> None:
        self.asked: list[EditInput] = []
        self.result: EditResult | None = None

    async def __call__(self, inp: EditInput) -> EditResult:
        self.asked.append(inp)
        assert self.result is not None
        return self.result


@pytest.fixture
def edits(control: Any) -> Iterator[Edits]:
    stand_in = Edits()
    control.state.workflows.handlers[MAPPING_EDIT_WORKFLOW] = stand_in
    yield stand_in
    control.state.workflows.handlers.pop(MAPPING_EDIT_WORKFLOW, None)


async def put(control: Any, headers: dict[str, str], dataset_id: str, body: dict[str, Any]) -> Any:
    return await control.client.put(f"/v1/mappings/{dataset_id}", json=body, headers=headers)


async def test_an_edit_is_saved_by_the_workflow(control: Any, org: dict[str, Any], edits: Edits) -> None:
    dataset_id, spec_id = str(uuid.uuid4()), str(uuid.uuid4())
    edits.result = EditResult("saved", spec_id, 4)
    r = await put(control, org["headers"], dataset_id, {"base_version": 3, "spec": SPEC})
    assert r.status_code == 200, r.text
    assert r.json() == {"spec_id": spec_id, "dataset_id": dataset_id, "version": 4, "status": "DRAFT"}
    # The org, tenant and person come from the caller's membership; the spec only as a person writes it.
    assert edits.asked == [EditInput(org["id"], org["tenant_id"], dataset_id, 3, SPEC, org["user_id"])]
    workflow, _, workflow_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (MAPPING_EDIT_WORKFLOW, MAPPING_TASK_QUEUE)
    assert workflow_id.startswith(f"wf:mapping-edit:{org['tenant_id']}:{dataset_id}.")


@pytest.mark.parametrize(
    ("result", "code", "slug"),
    [
        (EditResult("not_found"), 404, "not-found"),
        (EditResult("conflict", version=5), 409, "mapping-changed"),
        (EditResult("invalid", problems=["/fields/full_name/expr: no column 'nme'"]), 422, "mapping-invalid"),
    ],
)
async def test_what_is_not_saved(
    control: Any, org: dict[str, Any], edits: Edits, result: EditResult, code: int, slug: str
) -> None:
    edits.result = result
    r = await put(control, org["headers"], str(uuid.uuid4()), {"base_version": 3, "spec": SPEC})
    assert r.status_code == code, r.text
    body = r.json()
    assert body["type"].endswith(slug)
    if result.outcome == "conflict":
        assert body["latest_version"] == 5 and "Version 5 is the latest now" in body["detail"]
    if result.outcome == "invalid":
        assert body["problems"] == result.problems


async def test_without_a_mapping_worker_nothing_is_saved(control: Any, org: dict[str, Any]) -> None:
    r = await put(control, org["headers"], str(uuid.uuid4()), {"base_version": 0, "spec": SPEC})
    assert r.status_code == 503 and r.json()["type"].endswith("edit-unavailable")


async def test_the_edit_is_checked_first(control: Any, org: dict[str, Any], edits: Edits) -> None:
    dataset = str(uuid.uuid4())
    for path_id, body in (
        ("not-a-uuid", {"base_version": 0, "spec": SPEC}),
        (dataset, {"base_version": -1, "spec": SPEC}),
        (dataset, {"spec": SPEC}),
        (dataset, {"base_version": 0, "spec": SPEC | {"status": "ACCEPTED"}}),  # not the person's to write
        (dataset, {"base_version": 0, "spec": SPEC | {"provenance": {"proposer": "rules:x@1"}}}),
        (dataset, {"base_version": 0, "spec": {"target_entity": "person", "fields": {}}}),  # no key
    ):
        r = await put(control, org["headers"], path_id, body)
        assert r.status_code == 422, (body, r.text)
    huge = SPEC | {"fields": {f"f{i}": {"expr": "x" * 2000} for i in range(200)}}
    r = await put(control, org["headers"], dataset, {"base_version": 0, "spec": huge})
    assert r.status_code == 413 and r.json()["type"].endswith("mapping-too-large")
    assert edits.asked == []


@pytest.mark.parametrize(("role", "allowed"), [("data_manager", True), ("analyst", False), ("viewer", False)])
async def test_only_mapping_writers_edit(
    control: Any, org: dict[str, Any], edits: Edits, role: str, allowed: bool
) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    edits.result = EditResult("saved", str(uuid.uuid4()), 1)
    r = await put(
        control, control.auth(token, org["id"]), str(uuid.uuid4()), {"base_version": 0, "spec": SPEC}
    )
    assert r.status_code == (200 if allowed else 403), r.text
    assert len(edits.asked) == (1 if allowed else 0)


class Trials:
    """The live dry run's stand-in: records what it was asked and answers ``result`` with the asked preview ID."""

    def __init__(self) -> None:
        self.asked: list[TrialInput] = []
        self.result: TrialResult | None = None

    async def __call__(self, inp: TrialInput) -> TrialResult:
        self.asked.append(inp)
        assert self.result is not None
        r = self.result
        preview = inp.preview_id if r.outcome == "ran" else ""
        return TrialResult(r.outcome, preview, r.passed, r.sample_rows, r.problems)


@pytest.fixture
def trials(control: Any) -> Iterator[Trials]:
    stand_in = Trials()
    control.state.workflows.handlers[MAPPING_TRIAL_WORKFLOW] = stand_in
    yield stand_in
    control.state.workflows.handlers.pop(MAPPING_TRIAL_WORKFLOW, None)


async def dry_run(control: Any, headers: dict[str, str], dataset_id: str, body: dict[str, Any]) -> Any:
    return await control.client.post(f"/v1/mappings/{dataset_id}/dry-run", json=body, headers=headers)


async def test_a_live_dry_run_runs_on_the_dry_run_queue(
    control: Any, org: dict[str, Any], trials: Trials
) -> None:
    dataset_id = str(uuid.uuid4())
    failed = ["keys_unique: 1 row without a source key"]
    trials.result = TrialResult("ran", passed=False, sample_rows=4, problems=failed)
    r = await dry_run(control, org["headers"], dataset_id, {"spec": SPEC})
    assert r.status_code == 200, r.text
    (asked,) = trials.asked
    assert r.json() == {
        "dataset_id": dataset_id,
        "preview_id": asked.preview_id,
        "passed": False,
        "sample_rows": 4,
        "problems": failed,
    }
    assert asked == TrialInput(
        org["id"], org["tenant_id"], dataset_id, SPEC, org["user_id"], asked.preview_id
    )
    workflow, _, workflow_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (MAPPING_TRIAL_WORKFLOW, DRY_RUN_TASK_QUEUE)
    assert workflow_id == f"wf:mapping-trial:{org['tenant_id']}:{asked.preview_id}"


@pytest.mark.parametrize(
    ("result", "code", "slug"),
    [
        (TrialResult("not_found"), 404, "not-found"),
        (TrialResult("invalid", problems=["/source_pk: no column 'member_no'"]), 422, "mapping-invalid"),
    ],
)
async def test_what_does_not_run(
    control: Any, org: dict[str, Any], trials: Trials, result: TrialResult, code: int, slug: str
) -> None:
    trials.result = result
    r = await dry_run(control, org["headers"], str(uuid.uuid4()), {"spec": SPEC})
    assert r.status_code == code, r.text
    assert r.json()["type"].endswith(slug)
    if result.outcome == "invalid":
        assert r.json()["problems"] == result.problems


async def test_without_a_transform_worker_nothing_runs(
    control: Any, org: dict[str, Any], trials: Trials
) -> None:
    control.state.workflows.handlers.pop(MAPPING_TRIAL_WORKFLOW, None)
    r = await dry_run(control, org["headers"], str(uuid.uuid4()), {"spec": SPEC})
    assert r.status_code == 503 and r.json()["type"].endswith("dry-run-unavailable")
    bad = await dry_run(control, org["headers"], str(uuid.uuid4()), {"spec": SPEC | {"version": 2}})
    huge = SPEC | {"fields": {f"f{i}": {"expr": "x" * 2000} for i in range(200)}}
    too_large = await dry_run(control, org["headers"], str(uuid.uuid4()), {"spec": huge})
    assert (bad.status_code, too_large.status_code) == (422, 413)


@pytest.mark.parametrize(("role", "allowed"), [("data_manager", True), ("analyst", False)])
async def test_only_mapping_writers_dry_run(
    control: Any, org: dict[str, Any], trials: Trials, role: str, allowed: bool
) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    trials.result = TrialResult("ran", passed=True, sample_rows=4)
    r = await dry_run(control, control.auth(token, org["id"]), str(uuid.uuid4()), {"spec": SPEC})
    assert r.status_code == (200 if allowed else 403), r.text
    assert len(trials.asked) == (1 if allowed else 0)
