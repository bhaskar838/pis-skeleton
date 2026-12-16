"""Pinning an insight for the organisation (P3-T8c2, ADR-0107; SPEC §9.2 T-06).

A pin is the organisation's: T-06 shows pinned insights to every member above the feed. Pins live beside the insights
in the tenant's ``results`` schema, which this process never opens (plan D9), so pinning runs as
``InsightPinWorkflow`` on queue ``results`` and this module waits for it (``PIN_WAIT``), audits what changed in the
organisation's chain and answers:

- ``pinned`` / ``unpinned`` / ``unchanged`` (it was so already): 200 with whether the insight is pinned now. Only a
  change is audited (``insight.pinned``, ``insight.unpinned``), with the run and tool, never the insight's words;
- ``not_found``: 404, another organisation's insight included (the worker looked in the caller's tenant only);
- no answer in time, or no worker: 503. Pinning again is safe: the same request changes nothing twice.

Pinning needs ``insights:pin`` (owners, admins, data managers and analysts); everyone who reads insights sees pins.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from pydantic import BaseModel

from control_api import audit
from control_api.deps import OrgContext
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import (
    INSIGHT_PIN_WORKFLOW,
    RESULTS_TASK_QUEUE,
    InsightPinInput,
    InsightPinResult,
)

PIN_WAIT = timedelta(seconds=30)
PERMISSION = "insights:pin"


class InsightPinOut(BaseModel):
    insight_id: uuid.UUID
    pinned: bool
    changed: bool


async def pin(state: AppState, ctx: OrgContext, insight_id: uuid.UUID, *, pinned: bool) -> InsightPinOut:
    inp = InsightPinInput(str(ctx.org_id), ctx.tenant_id, str(insight_id), pinned, str(ctx.user.id))
    try:
        result: InsightPinResult = await state.workflows.execute(
            INSIGHT_PIN_WORKFLOW,
            inp,
            workflow_id=workflow_id("insight-pin", ctx.tenant_id, uuid.uuid4().hex),
            task_queue=RESULTS_TASK_QUEUE,
            result_type=InsightPinResult,
            execution_timeout=PIN_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="pin-unavailable",
            detail="The pin could not be confirmed just now. Try again in a minute: pinning again is safe.",
        ) from None
    if result.outcome == "not_found":
        raise not_found()
    changed = result.outcome in ("pinned", "unpinned")
    if changed:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            await audit.emit(
                session,
                actor=ctx.actor,
                action=f"insight.{result.outcome}",
                org_id=ctx.org_id,
                target_type="insight",
                target_id=str(insight_id),
                details={"run_id": result.run_id, "tool_id": result.tool_id},
            )
    return InsightPinOut(insight_id=insight_id, pinned=pinned, changed=changed)
