"""The toolkit recommendation (SPEC §7.3, T-01; P3-T5b, ADR-0092).

- ``POST /v1/assessments`` asks for an assessment of the active organisation and answers 202 without waiting
  (``tools:read``). Requests that come in while one runs make it run once more; none is lost.
- ``GET /v1/toolkit/recommendation`` is the latest version, with what changed since the one before
  (``tools:read``); 404 until the first assessment.
- ``POST /v1/toolkit/activate`` puts a recommended tool in the organisation's toolkit (``tools:manage``; P3-T6a,
  ADR-0093): 201 when it is new, 200 when it was there (re-pinned, or nothing new).
- ``GET /v1/toolkit/activations`` lists the toolkit, with the plan's primary cap and whether add-ons are free
  (``tools:read``); each tool with its run's params schema and default schedule (P3-T9c1).
- ``PATCH /v1/toolkit/activations/{tool_id}`` pauses a tool in the toolkit or resumes it (``tools:manage``; T-04,
  P3-T9c1, ADR-0098), and sets its schedule: the tool's default, the organisation's cron, or none (P3-T7d1,
  ADR-0103). Activating and changing a tool ask for the schedules' sync once committed.
- ``GET /v1/registry/tools`` and ``GET /v1/registry/tools/{tool_id}``: the marketplace's tools, the same for every
  organisation (``tools:read``; P3-T9b1, ADR-0096): T-02 searches and filters them, T-03 reads one with its
  requirements in words.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from control_api import activation, marketplace, schedules, toolkit
from control_api.activation import ActivateIn, ActivationChange, ActivationList, ActivationOut
from control_api.deps import OrgContext, StateDep, require
from control_api.marketplace import CATEGORY, QUERY_MAX, OfferedToolDetail, OfferedToolList
from control_api.models import ToolkitRecommendation
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError
from dcs_common.tenant import TenantContext

router = APIRouter(tags=["toolkit"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("tools:read"))]
Manager = Annotated[OrgContext, Depends(require("tools:manage"))]

ToolId = Annotated[str, Path(pattern=activation.TOOL_ID, max_length=131)]

Status = Literal["primary", "secondary", "locked", "not_relevant"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssessmentRequested(_Out):
    status: Literal["requested"] = "requested"


class RecommendationGap(_Out):
    path: str = Field(description="A DRP path, or profile.<field> of the Business Profile.")
    op: str
    value: Any = Field(description="What the manifest's test compares with.")
    negated: bool = Field(description="True: the test holds now and must stop holding.")
    actual: bool | int | float | None = Field(
        description="The path's value now when it is a number or a boolean; otherwise null."
    )


class UnlockHintOut(_Out):
    gaps: list[RecommendationGap] = Field(description="Closing any one of them meets this need.")
    connectors: list[str] = Field(description="Connector catalog IDs that can supply one of the gaps.")


class FactorOut(_Out):
    index: int = Field(description="Its place in the manifest's relevance.factors.")
    weight: float
    held: bool


class RequirementOut(_Out):
    index: int = Field(description="Its place among the manifest's top-level requirements (the root all's).")
    held: bool


class ExplanationOut(_Out):
    code: str = Field(description="The status, or secondary_overflow.")
    text: str
    reasons: list[str]


class RecommendationItem(_Out):
    tool_id: str
    version: str
    name: str
    category: str
    status: Status
    relevance: float
    eligible: bool
    core: bool = Field(description="The manifest names the business's industry, its group or every business.")
    overflow: bool = Field(description="A primary candidate beyond the plan's primary tools, so an add-on.")
    factors: list[FactorOut]
    requirements: list[RequirementOut] = Field(
        default_factory=list,
        description="Whether each top-level requirement held (P3-T9b1); empty in versions assessed before.",
    )
    unlock_hints: list[UnlockHintOut]
    explanation: ExplanationOut


class RecommendationChange(_Out):
    tool_id: str
    name: str
    from_: Status | None = Field(alias="from")
    to: Status | None
    kind: Literal["added", "removed", "unlocked", "locked", "changed"]

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class RecommendationSettings(_Out):
    relevant: float
    primary: float
    primary_cap: int


class Recommendation(_Out):
    version: int
    created_at: datetime
    drp_hash: str | None = Field(description="The DRP snapshot it read; null before the first load.")
    drp_generated_at: datetime | None
    profile_version: int
    scorer: str
    settings: RecommendationSettings
    items: list[RecommendationItem] = Field(description="By status, then relevance, then tool ID.")
    previous_version: int | None
    changes: list[RecommendationChange] = Field(
        description="Tools whose status changed since the previous version."
    )


@router.post(
    "/v1/assessments",
    response_model=AssessmentRequested,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for an assessment of the active organisation's toolkit",
)
async def request_assessment(state: StateDep, ctx: Reader) -> AssessmentRequested:
    if ctx.org_status != "active":
        raise ProblemError(409, slug="org-not-active", detail="The organisation is not ready yet.")
    await toolkit.request(state.workflows, ctx.org_id, ctx.tenant_id, "person")
    return AssessmentRequested()


@router.get(
    "/v1/toolkit/recommendation",
    response_model=Recommendation,
    summary="The active organisation's latest toolkit recommendation, with what changed",
)
async def latest_recommendation(state: StateDep, ctx: Reader) -> Recommendation:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        rows = (
            await s.scalars(
                select(ToolkitRecommendation)
                .where(ToolkitRecommendation.org_id == ctx.org_id)
                .order_by(ToolkitRecommendation.version.desc())
                .limit(2)
            )
        ).all()
    if not rows:
        raise ProblemError(
            404, slug="no-recommendation", detail="There is no recommendation yet: ask for an assessment."
        )
    latest, previous = rows[0], (rows[1] if len(rows) > 1 else None)
    return Recommendation(
        version=latest.version,
        created_at=latest.created_at,
        drp_hash=latest.drp_hash,
        drp_generated_at=latest.drp_generated_at,
        profile_version=latest.profile_version,
        scorer=latest.scorer,
        settings=RecommendationSettings(**latest.settings),
        items=[RecommendationItem(**i) for i in latest.items],
        previous_version=previous.version if previous is not None else None,
        changes=[RecommendationChange(**c) for c in toolkit.changes(previous.items, latest.items)]
        if previous
        else [],
    )


@router.post(
    "/v1/toolkit/activate",
    response_model=ActivationOut,
    status_code=status.HTTP_201_CREATED,
    summary="Activate a recommended tool for the active organisation",
    responses={200: {"model": ActivationOut, "description": "The tool was in the toolkit already"}},
)
async def activate_tool(body: ActivateIn, response: Response, state: StateDep, ctx: Manager) -> ActivationOut:
    out, outcome = await activation.activate(state, ctx, body)
    if (
        outcome != "unchanged"
    ):  # committed: runs see the change at once, not after the cache expires (ADR-0094)
        await state.entitlements.forget(TenantContext(ctx.org_id, ctx.tenant_id))
        await schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))  # its schedule, or a resumed one
    if outcome != "created":
        response.status_code = status.HTTP_200_OK
    return out


@router.get(
    "/v1/toolkit/activations",
    response_model=ActivationList,
    summary="The active organisation's toolkit: its activated tools and the plan's primary places",
)
async def list_activations(state: StateDep, ctx: Reader) -> ActivationList:
    return await activation.listing(state, ctx)


@router.patch(
    "/v1/toolkit/activations/{tool_id}",
    response_model=ActivationOut,
    summary="Pause or resume a tool in the active organisation's toolkit, or set its schedule (T-04)",
)
async def change_activation(
    tool_id: ToolId, body: ActivationChange, state: StateDep, ctx: Manager
) -> ActivationOut:
    out, changed = await activation.change(state, ctx, tool_id, body)
    if changed.status:  # committed: runs see the change at once (ADR-0094)
        await state.entitlements.forget(TenantContext(ctx.org_id, ctx.tenant_id))
    if changed.anything:  # and Temporal's schedule follows (ADR-0103)
        await schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))
    return out


@router.get(
    "/v1/registry/tools",
    response_model=OfferedToolList,
    summary="The tools the marketplace offers, searched and filtered by category (T-02)",
)
async def offered_tools(
    state: StateDep,
    ctx: Reader,
    q: Annotated[
        str | None, Query(max_length=QUERY_MAX, description="Words in a name or description.")
    ] = None,
    category: Annotated[
        str | None, Query(max_length=64, pattern=CATEGORY, description="A category or one above it: finance.")
    ] = None,
) -> OfferedToolList:
    return await marketplace.offered(state, ctx, q, category)


@router.get(
    "/v1/registry/tools/{tool_id}",
    response_model=OfferedToolDetail,
    summary="One tool the marketplace offers, with its requirements in words (T-03)",
)
async def offered_tool(tool_id: ToolId, state: StateDep, ctx: Reader) -> OfferedToolDetail:
    return await marketplace.detail(state, ctx, tool_id)
