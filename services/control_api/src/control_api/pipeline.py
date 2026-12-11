"""Replaying core, and restoring an older Tenant Pipeline Spec version (P2-T13b2c, ADR-0068, ADR-0074).

A replay rebuilds core from Bronze with the current TPS version, or with an older one, which it first makes live
again (a restore). Both run as ``ReplayWorkflow`` on queue ``transform``: the transform worker does the whole replay
in one transaction of the tenant's database, which this process never opens. A replay may take hours, so the API
does not wait: it starts the workflow, records who asked in the organisation's audit chain, and answers 202 with the
workflow's ID. The org's live channel then carries ``core.replayed`` (or ``core.replay_refused`` with the reason),
and data-api's ``GET /v1/tps`` shows the version core was built with.

The org and tenant come from the caller's membership. A version or batch of another organisation is not found by the
worker, which refuses the replay; nothing is written.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict, Field

from control_api import audit
from control_api.deps import OrgContext
from control_api.state import AppState
from dcs_common.ids import workflow_id
from dcs_contracts.workflows import REPLAY_WORKFLOW, TRANSFORM_TASK_QUEUE, ReplayInput

SEMVER = r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$"  # as tenant schema 0005's check
REQUESTED_ACTION = "pipeline.replay_requested"


class ReplayIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tps_version: str | None = Field(
        None, pattern=SEMVER, description="An older version to restore first; none: the current version."
    )
    from_batch: uuid.UUID | None = Field(
        None,
        description="Rebuild from this batch on, leaving earlier batches' rows as they are; none: every batch.",
    )


class ReplayOut(BaseModel):
    workflow_id: str
    tps_version: str | None


async def replay(state: AppState, ctx: OrgContext, body: ReplayIn) -> ReplayOut:
    inp = ReplayInput(
        str(ctx.org_id),
        ctx.tenant_id,
        f"user:{ctx.user.id}",
        body.tps_version,
        str(body.from_batch) if body.from_batch else None,
    )
    wf_id = workflow_id("replay", ctx.tenant_id, uuid.uuid4().hex)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await audit.emit(
            session,
            actor=ctx.actor,
            action=REQUESTED_ACTION,
            org_id=ctx.org_id,
            target_type="tps",
            target_id=body.tps_version or "current",
            details={"from_batch": inp.from_batch, "workflow_id": wf_id},
        )
    await state.workflows.start(REPLAY_WORKFLOW, inp, workflow_id=wf_id, task_queue=TRANSFORM_TASK_QUEUE)
    return ReplayOut(workflow_id=wf_id, tps_version=body.tps_version)
