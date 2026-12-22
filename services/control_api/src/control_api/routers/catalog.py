"""The connector catalog (P4-T2a, ADR-0128), the same for every organisation (``sources:read``):

- ``GET /v1/catalog?q=&category=&limit=``: the systems offered (in the release, enabled), by name; with ``q``, by
  how well they match it (trigram over their names, text search over their words), best first.
- ``GET /v1/catalog/{catalog_id}``: one, whole: its channels, what its API reaches and the evidence for it.
- ``POST /v1/catalog/requests``: a system the catalog does not list, kept for M-04's triage (``sources:write``,
  ADR-0144).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from control_api import acquisition, catalog
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import CatalogEntryOut, CatalogEntrySummaryOut, ConnectorRequestIn
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/catalog", tags=["sources"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
Writer = Annotated[OrgContext, Depends(require("sources:write"))]
CatalogId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,47}$")]


@router.get("", response_model=list[CatalogEntrySummaryOut], summary="Systems the catalog knows (O-02, S-02)")
async def list_catalog(
    state: StateDep,
    ctx: Reader,
    q: Annotated[str, Query(max_length=100, description="What the owner typed")] = "",
    category: Annotated[str | None, Query(pattern=r"^[a-z_]{2,32}$")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[CatalogEntrySummaryOut]:
    return await catalog.search(state, ctx.org_id, ctx.user.id, q, category, limit)


@router.get("/{catalog_id}", response_model=CatalogEntryOut, summary="One system the catalog knows")
async def get_catalog_entry(catalog_id: CatalogId, state: StateDep, ctx: Reader) -> CatalogEntryOut:
    return await catalog.get(state, ctx.org_id, ctx.user.id, catalog_id)


@router.post("/requests", status_code=202, summary="Ask for a system the catalog does not list (S-02)")
async def request_connector(body: ConnectorRequestIn, state: StateDep, ctx: Writer) -> None:
    await acquisition.request_connector(state, ctx, body.name)
