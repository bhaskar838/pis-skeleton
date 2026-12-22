"""M-04, the connector registry (SPEC §9.3; P4-T2b, ADR-0132), for DCS staff under ``/v1/admin``.

- ``GET /v1/admin/connectors``: every catalog entry with its evidence, its connector's versions and health, and the
  operator's values; ``GET /v1/admin/connectors/{id}``: one.
- ``PATCH /v1/admin/connectors/{id}``: the operator's values only (enabled, aliases, notes, a lower rate), audited.
- ``GET /v1/admin/catalog/candidates``: names organisations typed that the catalog did not know, once per name.
- ``POST /v1/admin/catalog/candidates/triage``: merge a name as an entry's alias, or mark it for research or
  rejected, for every organisation that typed it; audited without the name.

Permissions: ``platform:connectors:read`` to read, ``platform:connectors:write`` to change.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query

from control_api import catalog_admin
from control_api.deps import StaffContext, StateDep, staff_require
from control_api.schemas import (
    CandidateTriageIn,
    CatalogAdminEntryOut,
    CatalogAdminListOut,
    CatalogCandidateListOut,
    CatalogEntryPatchIn,
)
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/admin", tags=["admin: connector registry"], responses=PROBLEM_RESPONSES)

ConnectorsRead = Annotated[StaffContext, Depends(staff_require("platform:connectors:read"))]
ConnectorsWrite = Annotated[StaffContext, Depends(staff_require("platform:connectors:write"))]
CatalogId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,47}$")]


@router.get("/connectors", response_model=CatalogAdminListOut, summary="The connector registry (M-04)")
async def list_connectors(state: StateDep, ctx: ConnectorsRead) -> CatalogAdminListOut:
    return CatalogAdminListOut(items=await catalog_admin.list_entries(state))


@router.get(
    "/connectors/{catalog_id}", response_model=CatalogAdminEntryOut, summary="One catalog entry (M-04)"
)
async def get_connector(catalog_id: CatalogId, state: StateDep, ctx: ConnectorsRead) -> CatalogAdminEntryOut:
    return await catalog_admin.get_entry(state, catalog_id)


@router.patch(
    "/connectors/{catalog_id}",
    response_model=CatalogAdminEntryOut,
    summary="Change an entry's operator values",
)
async def change_connector(
    catalog_id: CatalogId, body: CatalogEntryPatchIn, state: StateDep, ctx: ConnectorsWrite
) -> CatalogAdminEntryOut:
    return await catalog_admin.change(state, ctx, catalog_id, body)


@router.get(
    "/catalog/candidates",
    response_model=CatalogCandidateListOut,
    summary="Names the catalog did not know (M-04)",
)
async def list_candidates(
    state: StateDep,
    ctx: ConnectorsRead,
    status: Annotated[Literal["new", "merged", "researching", "rejected"] | None, Query()] = "new",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> CatalogCandidateListOut:
    return CatalogCandidateListOut(items=await catalog_admin.list_candidates(state, status, limit))


@router.post("/catalog/candidates/triage", summary="Merge, research or reject a name (M-04)")
async def triage_candidate(body: CandidateTriageIn, state: StateDep, ctx: ConnectorsWrite) -> dict[str, int]:
    return {"rows": await catalog_admin.triage(state, ctx, body)}
