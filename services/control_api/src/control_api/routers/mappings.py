"""Mapping Spec versions: a person's decision (P2-T8b1, ADR-0063) and edit (P2-T13b2, ADR-0072), for D-03 and D-04.

- ``POST /v1/mappings/{spec_id}/decision``: accept or reject a version (``mapping:approve``); an accepted version
  replaces the dataset's live one.
- ``PUT /v1/mappings/{dataset_id}``: a person's edit becomes the dataset's next version, a draft, which is then
  dry-run (``mapping:write``; P2-T13b2, ADR-0072).
- ``POST /v1/mappings/{dataset_id}/dry-run``: a live dry run of what a person is writing, nothing saved
  (``mapping:write``; P2-T13b2b, ADR-0073); data-api serves its preview.
- ``POST /v1/mappings/{dataset_id}/help``: ask the DCS team about the dataset's mapping (``mapping:write``), and
  ``GET`` the newest such request (``mapping:read``) (P2-T13d3, ADR-0078).

Reading versions is data-api's (``/v1/reviews``, ``/v1/mappings``).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from control_api import concierge, mappings
from control_api.concierge import CaseOut, HelpIn, HelpOut
from control_api.deps import OrgContext, StateDep, require
from control_api.mappings import DecisionIn, DecisionOut, EditIn, EditOut, TrialIn, TrialOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/mappings", tags=["mappings"], responses=PROBLEM_RESPONSES)

Approver = Annotated[OrgContext, Depends(require("mapping:approve"))]
Editor = Annotated[OrgContext, Depends(require("mapping:write"))]
Reader = Annotated[OrgContext, Depends(require("mapping:read"))]


@router.post(
    "/{spec_id}/decision",
    response_model=DecisionOut,
    summary="Accept or reject a mapping version; an accepted one is loaded",
)
async def decide(spec_id: uuid.UUID, body: DecisionIn, state: StateDep, ctx: Approver) -> DecisionOut:
    return await mappings.decide(state, ctx, spec_id, body)


@router.put(
    "/{dataset_id}",
    response_model=EditOut,
    summary="Save a person's edit as the dataset's next mapping version, a draft",
)
async def edit(dataset_id: uuid.UUID, body: EditIn, state: StateDep, ctx: Editor) -> EditOut:
    return await mappings.edit(state, ctx, dataset_id, body)


@router.post(
    "/{dataset_id}/dry-run",
    response_model=TrialOut,
    summary="Dry-run a mapping a person is writing over the dataset's first rows, without saving it",
)
async def trial(dataset_id: uuid.UUID, body: TrialIn, state: StateDep, ctx: Editor) -> TrialOut:
    return await mappings.trial(state, ctx, dataset_id, body)


@router.post(
    "/{dataset_id}/help",
    response_model=HelpOut,
    summary="Ask the DCS team about a dataset's mapping (a concierge case; the open one if there is one)",
)
async def ask_help(dataset_id: uuid.UUID, body: HelpIn, state: StateDep, ctx: Editor) -> HelpOut:
    return await concierge.ask_help(state, ctx, dataset_id, body)


@router.get(
    "/{dataset_id}/help",
    response_model=CaseOut,
    summary="The newest request to the DCS team about a dataset's mapping",
)
async def latest_help(dataset_id: uuid.UUID, state: StateDep, ctx: Reader) -> CaseOut:
    return await concierge.latest_help(state, ctx, dataset_id)
