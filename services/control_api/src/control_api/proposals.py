"""A person's decision about an action proposal (P3-T8c1, ADR-0106; SPEC §7.6): approve, reject or comment.

Proposals live in the tenant's ``results`` schema, which this process never opens (plan D9). The decision runs as
``ProposalDecisionWorkflow`` on queue ``results``: the tool runner applies the governance rules and stores it as
``<tenant>_rw`` in one transaction. This module waits for the answer (``DECISION_WAIT``), audits what was decided in the
organisation's chain, and turns the answer into HTTP:

- ``decided``: 200 with the proposal's status and its approvals (a level-4 proposal stays ``open`` after the first);
- ``not_found``: 404, a proposal of another organisation included (the worker looked in the caller's tenant only);
- ``forbidden``: 403. Approving or rejecting a level 0-1 proposal needs ``actions:approve_basic``, 2 and above
  ``actions:approve_elevated``. A comment needs either;
- ``closed``: 409, it is approved, rejected or expired already; ``expired``: 409, its time has passed (now marked so);
- ``approved_already``: 409, this person approved this level-4 proposal already: a second person must;
- no answer in time, or no worker: 503. A decision the worker stored just before is found by a retry with the same
  ``Idempotency-Key`` (the decision's ID is made from it), which the worker answers as the first time.

Nothing is executed: what changes is the proposal's status (SPEC §7.6). A comment is a person's words: it goes to the
tenant DB only, never into the audit event, a log line or the live event.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from control_api import audit
from control_api.deps import OrgContext
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, forbidden, not_found
from dcs_contracts.workflows import (
    PROPOSAL_DECISION_WORKFLOW,
    RESULTS_TASK_QUEUE,
    ProposalDecisionInput,
    ProposalDecisionResult,
)

DECISION_WAIT = timedelta(seconds=30)
BASIC = "actions:approve_basic"
ELEVATED = "actions:approve_elevated"
ACTIONS = {
    "approve": "action_proposal.approved",
    "reject": "action_proposal.rejected",
    "comment": "action_proposal.commented",
}
KEYED = uuid.UUID(
    "6f1c2b4e-8f0a-5d3c-9b7e-2a4d6c8e0f13"
)  # the namespace of decision IDs made from a request's key


class ProposalDecisionIn(BaseModel):
    decision: Literal["approve", "reject", "comment"]
    comment: str | None = Field(
        None,
        max_length=2000,
        description="Why, in the person's words; required for a comment. Shown to the organisation's members.",
    )

    @model_validator(mode="after")
    def _words(self) -> ProposalDecisionIn:
        if self.comment is not None and not self.comment.strip():
            self.comment = None
        if self.decision == "comment" and self.comment is None:
            raise ValueError("a comment needs words")
        return self


class ProposalDecisionOut(BaseModel):
    proposal_id: uuid.UUID
    decision: Literal["approve", "reject", "comment"]
    status: Literal["open", "approved", "rejected", "expired"]
    governance_level: int
    approvals: int = Field(description="Different people who approved it.")
    approvals_needed: int = Field(description="2 at level 4, else 1.")


def decision_id(user_id: uuid.UUID, proposal_id: uuid.UUID, key: str | None) -> uuid.UUID:
    """A new ID, or one made from the request's ``Idempotency-Key``: the same request decides once."""
    return uuid.uuid5(KEYED, f"{user_id}:{proposal_id}:{key}") if key is not None else uuid.uuid4()


async def decide(
    state: AppState, ctx: OrgContext, proposal_id: uuid.UUID, body: ProposalDecisionIn, key: str | None
) -> ProposalDecisionOut:
    basic, elevated = ctx.has(BASIC), ctx.has(ELEVATED)
    if not (basic or elevated):
        raise forbidden(permission=BASIC)
    made = decision_id(ctx.user.id, proposal_id, key)
    inp = ProposalDecisionInput(
        str(ctx.org_id),
        ctx.tenant_id,
        str(proposal_id),
        str(made),
        body.decision,
        str(ctx.user.id),
        basic,
        elevated,
        body.comment,
    )
    try:
        result: ProposalDecisionResult = await state.workflows.execute(
            PROPOSAL_DECISION_WORKFLOW,
            inp,
            workflow_id=workflow_id("proposal-decision", ctx.tenant_id, made.hex),
            task_queue=RESULTS_TASK_QUEUE,
            result_type=ProposalDecisionResult,
            execution_timeout=DECISION_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="decision-unavailable",
            detail="The decision could not be confirmed just now. Try again in a minute: with the same "
            "Idempotency-Key, deciding again is safe.",
        ) from None
    level = result.governance_level
    if result.outcome == "not_found":
        raise not_found()
    if result.outcome == "forbidden":
        raise forbidden(
            detail=f"Approving or rejecting a level-{level} proposal needs the permission to approve level 2 and "
            "above.",
            permission=ELEVATED,
        )
    if result.outcome == "closed":
        raise ProblemError(409, slug="proposal-closed", detail=f"This proposal is {result.status} already.")
    if result.outcome == "expired":
        raise ProblemError(
            409, slug="proposal-expired", detail="This proposal expired before it was decided."
        )
    if result.outcome == "approved_already":
        raise ProblemError(
            409,
            slug="proposal-second-approver",
            detail="You approved this proposal already: a level-4 proposal needs a second person's approval.",
        )
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await audit.emit(
            session,
            actor=ctx.actor,
            action=ACTIONS[body.decision],
            org_id=ctx.org_id,
            target_type="action_proposal",
            target_id=str(proposal_id),
            details={
                "governance_level": level,
                "status": result.status,
                "approvals": result.approvals,
                "run_id": result.run_id,
                "tool_id": result.tool_id,
            },
        )
    return ProposalDecisionOut(
        proposal_id=proposal_id,
        decision=body.decision,
        status=result.status,  # type: ignore[arg-type]  # decided: one of the four
        governance_level=level,
        approvals=result.approvals,
        approvals_needed=result.approvals_needed,
    )
