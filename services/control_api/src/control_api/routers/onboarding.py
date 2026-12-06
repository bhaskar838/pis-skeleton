"""Onboarding (P1-T12b1, ADR-0038): the Business Profile vocabularies (O-01) and the organisation's consent (O-04).

- ``GET /v1/business-profile/options``: industries, business models, channels, goals ... from Business Profile v1,
  with their labels, for the pickers (``org:read``). The profile itself is saved with ``PATCH /v1/orgs/{id}/profile``.
- ``GET /v1/consent``: what the organisation agreed to; every member may see it (``org:read``).
- ``PUT /v1/consent``: accept the DPA and choose the LLM mode and retention (``governance:write``: owners).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from control_api import consent
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import BusinessProfileOptionsOut, ConsentIn, ConsentOut, ProfileOption
from dcs_common.problem import PROBLEM_RESPONSES
from dcs_contracts import business_profile as bp

router = APIRouter(prefix="/v1", tags=["onboarding"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("org:read"))]
Owner = Annotated[OrgContext, Depends(require("governance:write"))]


def _options(field: str) -> list[ProfileOption]:
    return [ProfileOption(code=o.code, label=o.label, group=o.group) for o in bp.options(field)]


@router.get(
    "/business-profile/options",
    response_model=BusinessProfileOptionsOut,
    summary="Business Profile v1 vocabularies for the O-01 pickers",
)
async def profile_options(ctx: Reader) -> BusinessProfileOptionsOut:
    return BusinessProfileOptionsOut(
        industries=_options("industry"),
        business_models=_options("business_model"),
        customer_types=_options("customer_type"),
        size_bands=_options("size_band"),
        channels=_options("channels"),
        goals=_options("goals"),
        max_goals=bp.max_items("goals"),
    )


@router.get("/consent", response_model=ConsentOut, summary="The organisation's consent (O-04)")
async def get_consent(state: StateDep, ctx: Reader) -> ConsentOut:
    return await consent.get_consent(state, ctx)


@router.put(
    "/consent", response_model=ConsentOut, summary="Accept the DPA, choose the LLM mode and retention"
)
async def put_consent(body: ConsentIn, state: StateDep, ctx: Owner) -> ConsentOut:
    return await consent.save_consent(state, ctx, body)
