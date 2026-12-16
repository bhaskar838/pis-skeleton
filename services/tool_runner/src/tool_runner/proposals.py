"""A person's decision about an action proposal (P3-T8c1, ADR-0106; SPEC §7.6), on queue ``results``.

control-api cannot open the tenant DB, so it runs ``ProposalDecisionWorkflow`` and waits; this activity applies the
governance rules and stores the decision as ``<tenant>_rw``, in one transaction with the proposal's row locked:

- the proposal must be in this tenant (``not_found`` otherwise: the org and tenant came from the caller's membership);
- approving or rejecting a proposal of level 0 or 1 needs ``actions:approve_basic``, of level 2 and above
  ``actions:approve_elevated`` (``forbidden``); a comment needs neither, and may be added whatever the status;
- only an ``open`` proposal is approved or rejected (``closed``). One whose ``expires_at`` has passed is marked
  ``expired`` then and there (``expired``);
- one rejection closes it, at any level. Level 4 is ``approved`` once two different people approved it; the same
  person approving twice is refused (``approved_already``); below 4 one approval is enough.

``results.action_decision`` is append-only (tenant schema 0014): each decision is a row, its ID made by control-api, so
a retried activity finds its row and answers as the first try did. Nothing is ever executed: a proposal's status is
all that changes. A comment is a person's words: it is stored, never logged, and never leaves the tenant DB but
through data-api to the organisation's members.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import asyncpg
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.realtime import MemoryPublisher, Publisher, org_channel
from control_api.tenant_rw import CredentialError, TenantRw
from dcs_common import context
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import (
    DECIDE_PROPOSAL_ACTIVITY,
    PROPOSAL_DECISIONS,
    TOOL_RUN_REFUSED,
    ProposalDecisionInput,
    ProposalDecisionResult,
)

log = logging.getLogger(__name__)

EVENT: Final = "action_proposal.updated"
ELEVATED_FROM: Final = 2  # levels 2 to 4 need actions:approve_elevated
TWO_APPROVERS_FROM: Final = 4
MAX_COMMENT: Final = 2000  # tenant schema 0014's check


def approvals_needed(level: int) -> int:
    return 2 if level >= TWO_APPROVERS_FROM else 1


def may_decide(level: int, *, basic: bool, elevated: bool) -> bool:
    return elevated if level >= ELEVATED_FROM else basic or elevated


def expiry(body: dict[str, Any]) -> datetime | None:
    """The proposal's ``expires_at`` (InsightResult v1: a date-time), or None when it has none it can be read as."""
    raw = body.get("expires_at")
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _body(raw: Any) -> dict[str, Any]:
    doc = json.loads(raw) if isinstance(raw, str) else raw
    return doc if isinstance(doc, dict) else {}


async def _approvals(conn: asyncpg.Connection, proposal_id: uuid.UUID) -> int:
    found = await conn.fetchval(
        "SELECT count(DISTINCT decided_by) FROM results.action_decision "
        "WHERE proposal_id = $1 AND decision = 'approve'",
        proposal_id,
    )
    return int(found or 0)


async def decide(
    conn: asyncpg.Connection, inp: ProposalDecisionInput, now: datetime
) -> ProposalDecisionResult:
    """Apply the rules and store the decision; the caller holds no transaction (this function makes one)."""
    proposal_id, decision_id = uuid.UUID(inp.proposal_id), uuid.UUID(inp.decision_id)
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT run_id, tool_id, governance_level, status, body FROM results.action_proposal "
            "WHERE id = $1 FOR UPDATE",
            proposal_id,
        )
        if row is None:
            return ProposalDecisionResult("not_found")
        level = int(row["governance_level"])

        def answer(outcome: str, status: str, approvals: int) -> ProposalDecisionResult:
            return ProposalDecisionResult(
                outcome, status, level, approvals, approvals_needed(level), row["run_id"], row["tool_id"]
            )

        if await conn.fetchval("SELECT 1 FROM results.action_decision WHERE id = $1", decision_id):
            return answer("decided", row["status"], await _approvals(conn, proposal_id))  # a retried activity
        if inp.decision != "comment":
            if not may_decide(level, basic=inp.basic, elevated=inp.elevated):
                return answer("forbidden", row["status"], await _approvals(conn, proposal_id))
            if row["status"] != "open":
                return answer("closed", row["status"], await _approvals(conn, proposal_id))
            ends = expiry(_body(row["body"]))
            if ends is not None and ends <= now:
                await conn.execute(
                    "UPDATE results.action_proposal SET status = 'expired', decided_at = $2 WHERE id = $1",
                    proposal_id,
                    now,
                )
                return answer("expired", "expired", await _approvals(conn, proposal_id))
        if inp.decision == "approve" and level >= TWO_APPROVERS_FROM:
            mine = await conn.fetchval(
                "SELECT 1 FROM results.action_decision "
                "WHERE proposal_id = $1 AND decision = 'approve' AND decided_by = $2",
                proposal_id,
                inp.user_id,
            )
            if mine:
                return answer("approved_already", row["status"], await _approvals(conn, proposal_id))
        await conn.execute(
            "INSERT INTO results.action_decision (id, proposal_id, decided_by, decision, comment, decided_at) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            decision_id,
            proposal_id,
            inp.user_id,
            inp.decision,
            inp.comment,
            now,
        )
        approvals = await _approvals(conn, proposal_id)
        status = row["status"]
        if inp.decision == "reject":
            status = "rejected"
        elif inp.decision == "approve" and approvals >= approvals_needed(level):
            status = "approved"
        if status != row["status"]:
            await conn.execute(
                "UPDATE results.action_proposal SET status = $2, decided_at = $3 WHERE id = $1",
                proposal_id,
                status,
                now,
            )
        return answer("decided", status, approvals)


def refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=TOOL_RUN_REFUSED, non_retryable=True)


def _now() -> datetime:
    return datetime.now(UTC)


def check(inp: ProposalDecisionInput) -> None:
    """What control-api already checked, checked again before anything is read: the input is the workflow's."""
    if inp.decision not in PROPOSAL_DECISIONS:
        raise refused("the decision must be approve, reject or comment")
    if inp.comment is not None and len(inp.comment) > MAX_COMMENT:
        raise refused(f"a comment is at most {MAX_COMMENT} characters")
    if inp.decision == "comment" and not (inp.comment or "").strip():
        raise refused("a comment needs words")
    try:
        uuid.UUID(inp.proposal_id), uuid.UUID(inp.decision_id), uuid.UUID(inp.user_id), uuid.UUID(inp.org_id)
    except ValueError:
        raise refused("an ID is not a UUID") from None


@dataclass
class ProposalActivities:
    tenants: TenantRw
    publisher: Publisher = field(default_factory=MemoryPublisher)
    clock: Callable[[], datetime] = field(default=_now)

    def all(self) -> list[Callable[..., Any]]:
        return [self.decide]

    @activity.defn(name=DECIDE_PROPOSAL_ACTIVITY)
    async def decide(self, inp: ProposalDecisionInput) -> ProposalDecisionResult:
        check(inp)
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        try:
            async with self.tenants.connect(ctx) as conn:
                result = await decide(conn, inp, self.clock())
        except CredentialError as e:
            raise refused(str(e)) from None
        if result.outcome in ("decided", "expired"):
            log.info(
                "action proposal decided",
                extra={"proposal_id": inp.proposal_id, "decision": inp.decision, "status": result.status},
            )
            event = {
                "type": EVENT,
                "proposal_id": inp.proposal_id,
                "run_id": result.run_id,
                "status": result.status,
                "approvals": result.approvals,
            }
            try:
                await self.publisher.publish(org_channel(inp.tenant_id), event)
            except Exception as exc:  # noqa: BLE001 - best effort: the row is the truth
                log.warning("proposal event not published", extra={"error": type(exc).__name__})
        return result
