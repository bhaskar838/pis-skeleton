"""A person's decision about a Mapping Spec version (P2-T8b1, ADR-0063).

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
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel

from control_api.deps import OrgContext
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import (
    MAPPING_DECISION_WORKFLOW,
    MAPPING_TASK_QUEUE,
    DecisionInput,
    DecisionResult,
)

DECISION_WAIT = timedelta(seconds=30)


class DecisionIn(BaseModel):
    decision: Literal["accept", "reject"]


class DecisionOut(BaseModel):
    spec_id: uuid.UUID
    dataset_id: uuid.UUID
    version: int
    status: Literal["ACCEPTED", "REJECTED"]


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
    )
