"""A person's decision about a Mapping Spec version (P2-T8b1, ADR-0063), and a person's edit (P2-T13b2, ADR-0072).

Versions live in the tenant's database, which this process never opens. The decision runs as
``MappingDecisionWorkflow`` on queue ``mapping``: the mapping worker records it as ``<tenant>_rw``, resolves the
version's review item and, for an accepted version, starts its load. This module waits for the answer
(``DECISION_WAIT``) and turns it into HTTP:

- ``decided``: 200 with the version's new status;
- ``not_found``: 404. That includes a version of another organisation: the worker looked in this organisation's
  database only (the org and tenant come from the caller's membership, never from the request);
- ``not_decidable``: 409. Only drafts are rejected, and only drafts and auto-accepted versions accepted; undoing a
  live version is a replay's (P2-T11);
- ``live_version``: 409. Another version of the dataset is live;
- no answer in time, or no worker: 503. Temporal ends the workflow after the same time. A decision it recorded just
  before is found by the person's retry, which the worker answers ``decided`` without writing again.

An accepted version replaces the dataset's live one, which the answer names (``superseded``); core is then rebuilt
from the dataset's batch on (ADR-0072).

An edit runs as ``MappingEditWorkflow`` on queue ``mapping`` the same way. The Workbench sends what a person writes
(``EditableSpec``) and the version it started from; the worker makes it the next version, a draft, after compiling it
for the dataset, and then dry-runs it:

- ``saved``: 200 with the new version;
- ``not_found``: 404 (no committed dataset of this organisation);
- ``conflict``: 409 with the latest version: someone saved or decided a version since the page was loaded;
- ``invalid``: 422 with the compiler's problems (spec paths and rules);
- no answer in time, or no worker: 503. An edit saved just before is the latest version when the page reloads.

A live dry run (P2-T13b2b, ADR-0073) runs ``MappingTrialWorkflow`` on queue ``dry-run``: the transform worker
compiles what a person is writing, dry-runs it over the dataset's first rows and keeps a preview of them for that
person in the tenant's database, with its summary. Nothing is saved as a version. The answer holds whether it
passed, the failed assertions and the preview's ID; data-api serves the summary and the rows
(``GET /v1/mappings/{dataset_id}/previews/{id}``): 200, 404, 422 with the problems, or 503 as above.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from control_api.deps import OrgContext
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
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

DECISION_WAIT = timedelta(seconds=30)
EDIT_WAIT = timedelta(seconds=30)
TRIAL_WAIT = timedelta(seconds=30)
MAX_SPEC_BYTES = (
    256 * 1024
)  # a spec of 200 fields with long expressions is far smaller; it travels in a workflow


class DecisionIn(BaseModel):
    decision: Literal["accept", "reject"]


class DecisionOut(BaseModel):
    spec_id: uuid.UUID
    dataset_id: uuid.UUID
    version: int
    status: Literal["ACCEPTED", "REJECTED"]
    superseded: uuid.UUID | None = Field(
        None, description="The live version this one replaced; core is rebuilt from the dataset's batch on."
    )
    relinked: bool = Field(
        False,
        description="Whether rows of other tables that refer to this one's are loaded again, as the records they "
        "refer to are made otherwise than before.",
    )


class EditableSpec(BaseModel):
    """What a person writes in the Workbench (contracts/mapping_spec.v3.json, without the dataset, version, status,
    provenance and confidences, which the worker sets). The worker checks the rest as the compiler will."""

    model_config = ConfigDict(extra="forbid")

    target_entity: str = Field(max_length=64)
    also_creates: list[str] | None = None
    row_filters: list[dict[str, Any]] | None = None
    unpivot: dict[str, Any] | None = None
    lookups: dict[str, Any] | None = None
    source_pk: str = Field(min_length=1, max_length=2000)
    fields: dict[str, Any]
    child_mappings: dict[str, Any] | None = None


class EditIn(BaseModel):
    base_version: int = Field(ge=0, description="The version the person edited; 0 when the dataset had none.")
    spec: EditableSpec


class EditOut(BaseModel):
    spec_id: uuid.UUID
    dataset_id: uuid.UUID
    version: int
    status: Literal["DRAFT"]


class TrialIn(BaseModel):
    spec: EditableSpec


class TrialOut(BaseModel):
    dataset_id: uuid.UUID
    preview_id: uuid.UUID = Field(
        description="data-api serves the summary and rows to whoever asked, for an hour."
    )
    passed: bool
    sample_rows: int
    problems: list[str] = Field(description="The failed assertions' reasons: names and counts, no values.")


async def decide(state: AppState, ctx: OrgContext, spec_id: uuid.UUID, body: DecisionIn) -> DecisionOut:
    inp = DecisionInput(str(ctx.org_id), ctx.tenant_id, str(spec_id), body.decision, str(ctx.user.id))
    try:
        result = await state.workflows.execute(
            MAPPING_DECISION_WORKFLOW,
            inp,
            workflow_id=workflow_id("mapping-decision", ctx.tenant_id, f"{spec_id}.{uuid.uuid4().hex[:12]}"),
            task_queue=MAPPING_TASK_QUEUE,
            result_type=DecisionResult,
            execution_timeout=DECISION_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="decision-unavailable",
            detail="The decision could not be confirmed just now. Try again in a minute: deciding again is safe.",
        ) from None
    if result.outcome == "not_found":
        raise not_found()
    if result.outcome == "not_decidable":
        raise ProblemError(
            409,
            slug="mapping-not-decidable",
            detail=f"This version is {result.status}: only a draft can be rejected, and only a draft or an "
            "auto-accepted version accepted.",
        )
    if result.outcome == "live_version":
        raise ProblemError(
            409,
            slug="mapping-live-version",
            detail="Another version of this dataset is live. It has to be replaced before this one can be accepted.",
        )
    return DecisionOut(
        spec_id=spec_id,
        dataset_id=uuid.UUID(result.dataset_id),
        version=result.version,
        status=result.status,  # type: ignore[arg-type]  # decided: ACCEPTED or REJECTED
        superseded=uuid.UUID(result.superseded) if result.superseded else None,
        relinked=bool(result.rebuild_from),
    )


async def edit(state: AppState, ctx: OrgContext, dataset_id: uuid.UUID, body: EditIn) -> EditOut:
    inp = EditInput(
        str(ctx.org_id), ctx.tenant_id, str(dataset_id), body.base_version, _spec(body.spec), str(ctx.user.id)
    )
    try:
        result = await state.workflows.execute(
            MAPPING_EDIT_WORKFLOW,
            inp,
            workflow_id=workflow_id("mapping-edit", ctx.tenant_id, f"{dataset_id}.{uuid.uuid4().hex[:12]}"),
            task_queue=MAPPING_TASK_QUEUE,
            result_type=EditResult,
            execution_timeout=EDIT_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="edit-unavailable",
            detail="The edit could not be confirmed just now. Reload the Workbench before trying again: it may "
            "have been saved.",
        ) from None
    if result.outcome == "not_found":
        raise not_found()
    if result.outcome == "conflict":
        raise ProblemError(
            409,
            slug="mapping-changed",
            detail=f"Version {result.version} is the latest now. Reload the Workbench to edit it.",
            latest_version=result.version,
        )
    if result.outcome == "invalid":
        raise ProblemError(
            422,
            slug="mapping-invalid",
            detail="The mapping does not compile for this dataset.",
            problems=result.problems,
        )
    return EditOut(
        spec_id=uuid.UUID(result.spec_id), dataset_id=dataset_id, version=result.version, status="DRAFT"
    )


def _spec(body: EditableSpec) -> dict[str, Any]:
    spec = body.model_dump(exclude_none=True)
    if len(json.dumps(spec, ensure_ascii=False).encode()) > MAX_SPEC_BYTES:
        raise ProblemError(413, slug="mapping-too-large", detail="The mapping is larger than 256 KiB.")
    return spec


async def trial(state: AppState, ctx: OrgContext, dataset_id: uuid.UUID, body: TrialIn) -> TrialOut:
    preview_id = uuid.uuid4()
    inp = TrialInput(
        str(ctx.org_id), ctx.tenant_id, str(dataset_id), _spec(body.spec), str(ctx.user.id), str(preview_id)
    )
    try:
        result = await state.workflows.execute(
            MAPPING_TRIAL_WORKFLOW,
            inp,
            workflow_id=workflow_id("mapping-trial", ctx.tenant_id, str(preview_id)),
            task_queue=DRY_RUN_TASK_QUEUE,
            result_type=TrialResult,
            execution_timeout=TRIAL_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="dry-run-unavailable",
            detail="The dry run did not finish just now. Try again in a minute.",
        ) from None
    if result.outcome == "not_found":
        raise not_found()
    if result.outcome == "invalid":
        raise ProblemError(
            422,
            slug="mapping-invalid",
            detail="The mapping does not compile for this dataset.",
            problems=result.problems,
        )
    return TrialOut(
        dataset_id=dataset_id,
        preview_id=uuid.UUID(result.preview_id),
        passed=result.passed,
        sample_rows=result.sample_rows,
        problems=result.problems,
    )
