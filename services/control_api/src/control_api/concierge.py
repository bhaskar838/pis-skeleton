"""Concierge cases (SPEC §5.10, M-08; P2-T13d3, ADR-0078): work for DCS staff, in ``concierge_case``.

Two sources open cases:

- the ingest pipeline (P1, ``parse_worker.concierge``): files nobody can read automatically yet
  (``unsupported_format``, ``database_too_large``), grouped per organisation and format;
- a person in the Mapping Workbench (D-03) who asks the DCS team about a dataset's mapping (``mapping_help``).

A request for help names the dataset and a reason from a fixed list. The dataset lives in the tenant's database,
which this process never opens, so ``MappingHelpWorkflow`` (queue ``mapping``) checks it is the organisation's and
answers with what staff may see of it: row and column counts, the newest version's number, status, CBM target and
confidence, and its open review items' reason codes. Never the dataset's name, a header, a value or a file name. One
case stays open per dataset: asking again while it is open returns it (``created`` false). Opening a case is audited
in the organisation's chain.

Staff list cases across organisations, read one with its history (the audit events about it), and change its status
or take it (``platform:concierge:write``). Each change is audited in the organisation's chain, so the customer sees it
in G-04. A resolved or closed case is final: the next request, or the next file, opens a new one.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, text

from control_api import audit
from control_api.deps import OrgContext, StaffContext
from control_api.models import AuditEvent, ConciergeCase, Org
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import uuid7, workflow_id
from dcs_common.problem import ProblemError, conflict, not_found
from dcs_contracts.workflows import MAPPING_HELP_WORKFLOW, MAPPING_TASK_QUEUE, HelpInput, HelpSubject

KIND_MAPPING_HELP = "mapping_help"
OPEN = ("open", "in_progress", "waiting_tenant")
FINAL = ("resolved", "closed")
STATUSES = (*OPEN, *FINAL)
HELP_WAIT = timedelta(seconds=30)
OPENED_ACTION = "concierge.case_opened"
UPDATED_ACTION = "concierge.case_updated"
HISTORY = 50  # the newest audit events shown with a case

HelpReason = Literal["wrong_entity", "fields", "dry_run", "other"]
Status = Literal["open", "in_progress", "waiting_tenant", "resolved", "closed"]


class HelpIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: HelpReason


class CaseOut(BaseModel):
    """A case as the organisation sees it."""

    id: uuid.UUID
    kind: str
    status: str
    reason: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    resolved_at: datetime | None = None


class HelpOut(CaseOut):
    created: bool  # False: the dataset had an open case already, which is returned


class CaseRow(BaseModel):
    id: uuid.UUID
    org_id: uuid.UUID
    tenant_id: str
    org_name: str
    org_slug: str
    kind: str
    status: str
    assignee: str | None
    facts: dict[
        str, Any
    ]  # the payload without its lists of uploads: IDs, counts, formats, CBM names, reasons
    created_at: datetime
    updated_at: datetime | None
    resolved_at: datetime | None


class CaseList(BaseModel):
    items: list[CaseRow]
    next_cursor: str | None = None
    by_status: dict[str, int]  # every case, for the tabs
    open_by_kind: dict[str, int]  # cases not yet resolved or closed


class CaseEvent(BaseModel):
    ts: datetime
    action: str
    actor_type: str
    actor_id: str | None
    details: dict[str, Any]


class CaseDetail(CaseRow):
    payload: dict[str, Any]
    history: list[CaseEvent]


class CaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Status | None = None
    assign: Literal["me", "nobody"] | None = None


def case_out(case: ConciergeCase) -> CaseOut:
    reason = case.payload.get("reason")
    return CaseOut(
        id=case.id,
        kind=case.kind,
        status=case.status,
        reason=reason if isinstance(reason, str) else None,
        created_at=case.created_at,
        updated_at=case.updated_at,
        resolved_at=case.resolved_at,
    )


def _open_help(org_id: uuid.UUID, dataset_id: uuid.UUID) -> Any:
    return (
        select(ConciergeCase)
        .where(
            ConciergeCase.org_id == org_id,
            ConciergeCase.kind == KIND_MAPPING_HELP,
            ConciergeCase.payload["dataset_id"].astext == str(dataset_id),
        )
        .order_by(ConciergeCase.created_at.desc(), ConciergeCase.id.desc())
    )


async def _subject(state: AppState, ctx: OrgContext, dataset_id: uuid.UUID) -> HelpSubject:
    try:
        found: HelpSubject = await state.workflows.execute(
            MAPPING_HELP_WORKFLOW,
            HelpInput(str(ctx.org_id), ctx.tenant_id, str(dataset_id)),
            workflow_id=workflow_id("mapping-help", ctx.tenant_id, f"{dataset_id}.{uuid.uuid4().hex[:12]}"),
            task_queue=MAPPING_TASK_QUEUE,
            result_type=HelpSubject,
            execution_timeout=HELP_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="help-unavailable",
            detail="The request could not be sent just now. Try again in a minute.",
        ) from None
    if found.outcome != "found":
        raise not_found()
    return found


async def ask_help(state: AppState, ctx: OrgContext, dataset_id: uuid.UUID, body: HelpIn) -> HelpOut:
    """Open a ``mapping_help`` case about the dataset, or return the one that is open."""
    found = await _subject(state, ctx, dataset_id)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        # one open case per dataset: two people asking at once wait for each other here
        await s.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"concierge:{ctx.org_id}:{dataset_id}"},
        )
        existing = (
            await s.scalars(_open_help(ctx.org_id, dataset_id).where(ConciergeCase.status.in_(OPEN)).limit(1))
        ).first()
        if existing is not None:
            return HelpOut(**case_out(existing).model_dump(), created=False)
        now = datetime.now(UTC)
        case = ConciergeCase(
            id=uuid7(),
            org_id=ctx.org_id,
            kind=KIND_MAPPING_HELP,
            status="open",
            created_at=now,
            payload={
                "dataset_id": str(dataset_id),
                "reason": body.reason,
                "asked_by": str(ctx.user.id),
                "rows": found.rows,
                "columns": found.columns,
                "version": found.version,
                "version_status": found.status,
                "target": found.target,
                "confidence": found.confidence,
                "review_reasons": found.reasons,
            },
        )
        s.add(case)
        await audit.emit(
            s,
            actor=ctx.actor,
            action=OPENED_ACTION,
            org_id=ctx.org_id,
            target_type="concierge_case",
            target_id=str(case.id),
            details={"kind": KIND_MAPPING_HELP, "dataset_id": str(dataset_id), "reason": body.reason},
        )
    return HelpOut(**case_out(case).model_dump(), created=True)


async def latest_help(state: AppState, ctx: OrgContext, dataset_id: uuid.UUID) -> CaseOut:
    """The newest ``mapping_help`` case about the dataset, open or not; 404 when nobody asked."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        case = (await s.scalars(_open_help(ctx.org_id, dataset_id).limit(1))).first()
    if case is None:
        raise not_found("Nobody has asked the DCS team about this dataset.")
    return case_out(case)


# --------------------------------------------------------------------------------------------- staff (M-08)
def _facts(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "recent"}


def _row(case: ConciergeCase, org: Org) -> dict[str, Any]:
    return {
        "id": case.id,
        "org_id": case.org_id,
        "tenant_id": org.tenant_id,
        "org_name": org.name,
        "org_slug": org.slug,
        "kind": case.kind,
        "status": case.status,
        "assignee": case.assignee,
        "facts": _facts(case.payload),
        "created_at": case.created_at,
        "updated_at": case.updated_at,
        "resolved_at": case.resolved_at,
    }


async def list_cases(
    state: AppState,
    *,
    status: str,
    kind: str | None,
    org_id: uuid.UUID | None,
    cursor: uuid.UUID | None,
    limit: int,
) -> CaseList:
    stmt = select(ConciergeCase, Org).join(Org, Org.id == ConciergeCase.org_id)
    if status == "active":
        stmt = stmt.where(ConciergeCase.status.in_(OPEN))
    elif status != "all":
        stmt = stmt.where(ConciergeCase.status == status)
    if kind:
        stmt = stmt.where(ConciergeCase.kind == kind)
    if org_id:
        stmt = stmt.where(ConciergeCase.org_id == org_id)
    if cursor:
        stmt = stmt.where(ConciergeCase.id < cursor)
    async with state.db.platform_tx() as s:
        rows = (await s.execute(stmt.order_by(ConciergeCase.id.desc()).limit(limit + 1))).all()
        by_status = dict(
            (await s.execute(select(ConciergeCase.status, func.count()).group_by(ConciergeCase.status))).all()
        )
        open_by_kind = dict(
            (
                await s.execute(
                    select(ConciergeCase.kind, func.count())
                    .where(ConciergeCase.status.in_(OPEN))
                    .group_by(ConciergeCase.kind)
                )
            ).all()
        )
    return CaseList(
        items=[CaseRow(**_row(c, o)) for c, o in rows[:limit]],
        next_cursor=str(rows[limit - 1][0].id) if len(rows) > limit else None,
        by_status={st: by_status.get(st, 0) for st in STATUSES},
        open_by_kind=open_by_kind,
    )


async def _detail(s: Any, case: ConciergeCase) -> CaseDetail:
    org = await s.get(Org, case.org_id)
    events = (
        await s.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.org_id == case.org_id,
                AuditEvent.target_type == "concierge_case",
                AuditEvent.target_id == str(case.id),
            )
            .order_by(AuditEvent.id.desc())
            .limit(HISTORY)
        )
    ).all()
    history = [
        CaseEvent(
            ts=e.ts, action=e.action, actor_type=e.actor_type, actor_id=e.actor_id, details=e.details or {}
        )
        for e in reversed(events)
    ]
    return CaseDetail(**_row(case, org), payload=case.payload, history=history)


async def case_detail(state: AppState, case_id: uuid.UUID) -> CaseDetail:
    async with state.db.platform_tx() as s:
        case = await s.get(ConciergeCase, case_id)
        if case is None:
            raise not_found()
        return await _detail(s, case)


def staff_name(ctx: StaffContext) -> str:
    p = ctx.principal
    return p.email or p.name or p.subject


async def update_case(state: AppState, ctx: StaffContext, case_id: uuid.UUID, body: CaseUpdate) -> CaseDetail:
    """Change a case's status or who has it; audited in the organisation's chain. A final case does not change."""
    if body.status is None and body.assign is None:
        raise ProblemError(422, slug="nothing-to-change", detail="Send a status, an assignment or both.")
    async with state.db.platform_tx() as s:
        case = await s.get(ConciergeCase, case_id, with_for_update=True)
        if case is None:
            raise not_found()
        assignee = (
            None if body.assign == "nobody" else staff_name(ctx) if body.assign == "me" else case.assignee
        )
        status = body.status or case.status
        if (status, assignee) == (case.status, case.assignee):
            return await _detail(s, case)  # nothing changes: nothing is written
        if case.status in FINAL:
            raise conflict(f"The case is {case.status}: it does not change. A new request opens a new case.")
        details: dict[str, Any] = {"kind": case.kind}
        if status != case.status:
            details |= {"status": status, "previous": case.status}
        if assignee != case.assignee:
            details["assignee"] = "assigned" if assignee else "unassigned"
        now = datetime.now(UTC)
        case.status, case.assignee, case.updated_at = status, assignee, now
        if status in FINAL:
            case.resolved_at = now
        await audit.emit(
            s,
            actor=ctx.actor,
            action=UPDATED_ACTION,
            org_id=case.org_id,
            target_type="concierge_case",
            target_id=str(case.id),
            details=details,
        )
        await s.flush()
        return await _detail(s, case)
