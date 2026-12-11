"""M-08 concierge queue (SPEC §9 M-08, P2-T13d3, ADR-0078): DCS staff's view of ``concierge_case``.

- ``GET /v1/admin/concierge``: cases across organisations, newest first; by default the ones not yet resolved or
  closed, with counts by status and open cases by kind.
- ``GET /v1/admin/concierge/{case_id}``: one case with its payload (IDs, counts, formats, CBM names, reason codes:
  never values or file names) and its history, the audit events about it.
- ``PATCH /v1/admin/concierge/{case_id}``: change the status or take the case (``platform:concierge:write``); audited
  in the organisation's chain.

Reading needs ``platform:tenants:read`` and is not audited: a case holds tenant metadata only.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from control_api import concierge
from control_api.concierge import CaseDetail, CaseList, CaseUpdate
from control_api.deps import StaffContext, StateDep, staff_require
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/admin/concierge", tags=["admin: concierge"], responses=PROBLEM_RESPONSES)

TenantsRead = Annotated[StaffContext, Depends(staff_require("platform:tenants:read"))]
ConciergeWrite = Annotated[StaffContext, Depends(staff_require("platform:concierge:write"))]


@router.get("", response_model=CaseList, summary="Concierge cases across organisations (M-08)")
async def list_cases(
    state: StateDep,
    ctx: TenantsRead,
    status: Annotated[
        str, Query(pattern=r"^(active|all|open|in_progress|waiting_tenant|resolved|closed)$")
    ] = "active",
    kind: Annotated[str | None, Query(pattern=r"^[a-z][a-z_]{1,39}$")] = None,
    org_id: uuid.UUID | None = None,
    cursor: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> CaseList:
    return await concierge.list_cases(
        state, status=status, kind=kind, org_id=org_id, cursor=cursor, limit=limit
    )


@router.get("/{case_id}", response_model=CaseDetail, summary="One concierge case with its history (M-08)")
async def case_detail(case_id: uuid.UUID, state: StateDep, ctx: TenantsRead) -> CaseDetail:
    return await concierge.case_detail(state, case_id)


@router.patch(
    "/{case_id}", response_model=CaseDetail, summary="Change a concierge case's status or take it (M-08)"
)
async def update_case(
    case_id: uuid.UUID, body: CaseUpdate, state: StateDep, ctx: ConciergeWrite
) -> CaseDetail:
    return await concierge.update_case(state, ctx, case_id, body)
