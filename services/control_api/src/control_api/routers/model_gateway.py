"""M-11 Model Gateway and LLM usage (SPEC §9 M-11, P2-T13d1, ADR-0076).

``GET /v1/admin/llm``: what staff need to run the gateway, from the Control DB and the panel.
- the panel's switch, mapping model, monthly budget and cache lifetime;
- the models DCS may use and, for each region that is not disabled, the route the mapping takes there (model and
  prices) or why it has none (the panel must change);
- the metered calls of a window (``llm_call``): totals, by task and prompt version, by provider, model and region,
  and by tenant with what each spent this calendar month; the most recent failed calls.

Every figure is counted or summed by Postgres over the meter's rows. The meter holds what a call was for, what it cost
and how it ended, never prompt or answer text, and an error is a code. Staff see tenant metadata only (SPEC §8.3);
reading this changes nothing, so it is not audited.

control-api never imports the gateway (ADR-0048), so a prompt version shows here once a call has used it.

Permission: ``platform:dashboard:read``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select, text

from control_api.config.llm_models import MAPPING_MODELS
from control_api.config.registry import MAPPING_MODEL
from control_api.deps import StaffContext, StateDep, staff_require
from control_api.llm import LLM_BUDGET, LLM_CACHE_DAYS, LLM_ENABLED, MONTH_START, RouteError, mapping_route
from control_api.models import LlmCallRecord, Org, Region
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/admin/llm", tags=["admin: model gateway"], responses=PROBLEM_RESPONSES)

DashboardRead = Annotated[StaffContext, Depends(staff_require("platform:dashboard:read"))]

TOP_TENANTS = 50
RECENT_ERRORS = 20
FAILED = ("invalid", "refused", "error")


class Usage(BaseModel):
    calls: int
    ok: int
    invalid: int  # the answer did not fit the prompt's schema, even after the repair turn
    refused: int
    errors: int  # the provider failed
    tokens_in: int
    tokens_out: int
    cost_micros: int  # millionths of a US dollar
    latency_p50_ms: int | None
    latency_p95_ms: int | None


class TaskUsage(Usage):
    task: str
    prompt_version: str
    first_at: datetime
    last_at: datetime


class ProviderUsage(Usage):
    provider: str
    model: str
    region: str


class TenantUsage(Usage):
    org_id: uuid.UUID
    tenant_id: str | None
    name: str
    region: str
    month_cost_micros: int  # this calendar month (UTC), whatever the window


class FailedCall(BaseModel):
    ts: datetime
    org_id: uuid.UUID
    tenant_id: str | None
    task: str
    prompt_version: str
    provider: str
    model: str
    region: str
    attempt: int
    status: str
    error: str | None  # a code, never a provider's message


class ModelOut(BaseModel):
    id: str
    name: str
    regions: list[str]
    selected: bool


class RouteOut(BaseModel):
    region: str
    region_name: str
    region_status: str
    model: str
    input_per_mtok: str | None  # US$ per million tokens
    output_per_mtok: str | None
    problem: str | None  # why the region has no route: what to change in the panel


class LlmOverview(BaseModel):
    days: int
    since: datetime
    enabled: bool
    mapping_model: str
    monthly_budget_usd: int
    cache_days: int
    models: list[ModelOut]
    routes: list[RouteOut]
    totals: Usage
    by_task: list[TaskUsage]
    by_provider: list[ProviderUsage]
    by_tenant: list[TenantUsage]
    recent_failures: list[FailedCall]


def _usage_columns() -> tuple[Any, ...]:
    c = LlmCallRecord
    return (
        func.count().label("calls"),
        func.count().filter(c.status == "ok").label("ok"),
        func.count().filter(c.status == "invalid").label("invalid"),
        func.count().filter(c.status == "refused").label("refused"),
        func.count().filter(c.status == "error").label("errors"),
        func.coalesce(func.sum(c.tokens_in), 0).label("tokens_in"),
        func.coalesce(func.sum(c.tokens_out), 0).label("tokens_out"),
        func.coalesce(func.sum(c.cost_micros), 0).label("cost_micros"),
        func.percentile_disc(0.5).within_group(c.latency_ms).label("latency_p50_ms"),
        func.percentile_disc(0.95).within_group(c.latency_ms).label("latency_p95_ms"),
    )


def _usage(row: Any) -> dict[str, Any]:
    return {name: getattr(row, name) for name in Usage.model_fields}


async def _routes(state: Any, model: str) -> list[RouteOut]:
    async with state.db.platform_tx() as s:
        regions = (
            await s.execute(
                select(Region.code, Region.name, Region.status)
                .where(Region.status != "disabled")
                .order_by(Region.sort, Region.code)
            )
        ).all()
    out: list[RouteOut] = []
    for code, name, status in regions:
        try:
            route = await mapping_route(state.config, code)
        except RouteError as exc:
            out.append(
                RouteOut(
                    region=code,
                    region_name=name,
                    region_status=status,
                    model=model,
                    input_per_mtok=None,
                    output_per_mtok=None,
                    problem=str(exc),
                )
            )
            continue
        out.append(
            RouteOut(
                region=code,
                region_name=name,
                region_status=status,
                model=route.model,
                input_per_mtok=str(route.input_per_mtok),
                output_per_mtok=str(route.output_per_mtok),
                problem=None,
            )
        )
    return out


@router.get("", response_model=LlmOverview, summary="Model Gateway settings, routes and usage (M-11)")
async def overview(
    state: StateDep, ctx: DashboardRead, days: Annotated[int, Query(ge=1, le=90)] = 30
) -> LlmOverview:
    since = datetime.now(UTC) - timedelta(days=days)
    model = await state.config.get_str(MAPPING_MODEL)
    c = LlmCallRecord
    usage = _usage_columns()
    async with state.db.platform_tx() as s:
        totals = (await s.execute(select(*usage).where(c.ts >= since))).one()
        tasks = (
            await s.execute(
                select(
                    c.task,
                    c.prompt_version,
                    func.min(c.ts).label("first_at"),
                    func.max(c.ts).label("last_at"),
                    *usage,
                )
                .where(c.ts >= since)
                .group_by(c.task, c.prompt_version)
                .order_by(c.task, func.max(c.ts).desc())
            )
        ).all()
        providers = (
            await s.execute(
                select(c.provider, c.model, c.region, *usage)
                .where(c.ts >= since)
                .group_by(c.provider, c.model, c.region)
                .order_by(func.count().desc(), c.provider, c.model, c.region)
            )
        ).all()
        tenants = (
            await s.execute(
                select(Org.id, Org.tenant_id, Org.name, Org.region, *usage)
                .select_from(c)
                .join(Org, Org.id == c.org_id)
                .where(c.ts >= since)
                .group_by(Org.id)
                .order_by(func.sum(c.cost_micros).desc(), Org.id)
                .limit(TOP_TENANTS)
            )
        ).all()
        month: dict[uuid.UUID, int] = {}
        if tenants:
            for org_id, spent in await s.execute(
                select(c.org_id, func.sum(c.cost_micros))
                .where(c.org_id.in_([t.id for t in tenants]), c.ts >= text(MONTH_START))
                .group_by(c.org_id)
            ):
                month[org_id] = int(spent or 0)
        failures = (
            await s.execute(
                select(c, Org.tenant_id)
                .join(Org, Org.id == c.org_id)
                .where(c.ts >= since, c.status.in_(FAILED))
                .order_by(c.ts.desc(), c.id)
                .limit(RECENT_ERRORS)
            )
        ).all()
    return LlmOverview(
        days=days,
        since=since,
        enabled=await state.config.get_bool(LLM_ENABLED),
        mapping_model=model,
        monthly_budget_usd=await state.config.get_int(LLM_BUDGET),
        cache_days=await state.config.get_int(LLM_CACHE_DAYS),
        models=[
            ModelOut(id=m.id, name=m.name, regions=sorted(m.regions), selected=m.id == model)
            for m in MAPPING_MODELS
        ],
        routes=await _routes(state, model),
        totals=Usage(**_usage(totals)),
        by_task=[
            TaskUsage(
                task=r.task,
                prompt_version=r.prompt_version,
                first_at=r.first_at,
                last_at=r.last_at,
                **_usage(r),
            )
            for r in tasks
        ],
        by_provider=[
            ProviderUsage(provider=r.provider, model=r.model, region=r.region, **_usage(r)) for r in providers
        ],
        by_tenant=[
            TenantUsage(
                org_id=r.id,
                tenant_id=r.tenant_id,
                name=r.name,
                region=r.region,
                month_cost_micros=month.get(r.id, 0),
                **_usage(r),
            )
            for r in tenants
        ],
        recent_failures=[
            FailedCall(
                ts=call.ts,
                org_id=call.org_id,
                tenant_id=tenant_id,
                task=call.task,
                prompt_version=call.prompt_version,
                provider=call.provider,
                model=call.model,
                region=call.region,
                attempt=call.attempt,
                status=call.status,
                error=call.error,
            )
            for call, tenant_id in failures
        ],
    )
