"""Activating a tool (SPEC §7.4, P3-T6a, ADR-0093): putting a recommended tool in the organisation's toolkit.

``POST /v1/toolkit/activate`` follows the latest recommendation (ADR-0092):

* a **primary** tool is activated as ``PRIMARY``, while the organisation's primary activations stay within the plan's
  cap (the panel's ``engine_bay.primary_tool_cap`` until P8);
* a **secondary** tool (an add-on, or a primary candidate beyond the cap) as ``ADDON``, only while add-ons are free
  (``engine_bay.addons_free``): until P8 nobody can buy one;
* a **locked** or **not relevant** tool is refused: it needs data first, or is not for this business.

An activation pins the minor version the recommendation assessed (``1.4`` for ``1.4.2``). Runs use that minor's
newest released patch; a new minor or major is taken by activating again, which moves the pin. Activating again with
nothing new changes nothing. Every activation and re-activation is audited in the organisation's chain.

``PATCH /v1/toolkit/activations/{tool_id}`` pauses a tool in the toolkit or resumes it (T-04, P3-T9c1, ADR-0098): a
paused tool's runs are refused with the reason ``paused`` (ADR-0094) and a primary one keeps its place in the cap. It
also sets the tool's schedule (P3-T7d1, ADR-0103): the tool's default, the organisation's own cron, or none; a
paused tool's schedule is paused with it. The routes ask for the schedules' sync after they commit (``schedules``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit, schedules
from control_api.deps import OrgContext
from control_api.models import Org, SandboxUsage, Tool, ToolActivation, ToolkitRecommendation, ToolVersion
from control_api.quota import MONTH_START, QUOTA
from control_api.state import AppState
from control_api.tool_registry import SEMVER, semver_key
from control_api.toolkit import ASSESSABLE, CAP
from dcs_common.ids import uuid7
from dcs_common.problem import ProblemError, not_found

PRIMARY: Final = "PRIMARY"
ADDON: Final = "ADDON"
ADDONS_FREE: Final = "engine_bay.addons_free"
ACTIVATED_ACTION: Final = "tool.activated"
PAUSED_ACTION: Final = "tool.paused"
RESUMED_ACTION: Final = "tool.resumed"
TOOL_ID: Final = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$"
Outcome = Literal["created", "updated", "unchanged"]


class ActivateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_id: str = Field(pattern=TOOL_ID, max_length=131, examples=["ref.revenue_by_month"])


class ScheduleOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["default", "custom", "off"] = Field(
        description="default: the tool's own schedule; custom: the organisation's cron; off: runs only when started."
    )
    cron: str | None = Field(
        description="The cron scheduled runs follow (five fields), in timezone; null: no scheduled runs.",
        examples=["0 6 * * *"],
    )
    timezone: str = Field(description="The organisation's time zone (its business profile's), else UTC.")
    blocked: Literal["needs_params", "invalid_cron"] | None = Field(
        description="Why a chosen schedule cannot run: the version needs parameters a scheduled run cannot give, "
        "or the tool's default cron is out of range."
    )


class ScheduleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["default", "custom", "off"]
    cron: str | None = Field(
        None,
        max_length=schedules.MAX_CRON,
        description="custom only: five fields (minute, hour, day of the month, month, day of the week), in the "
        "organisation's time zone; at most once an hour, so the minute is one number.",
        examples=["30 7 * * 1-5"],
    )

    @model_validator(mode="after")
    def _cron_fits_kind(self) -> ScheduleIn:
        if self.kind != "custom":
            if self.cron is not None:
                raise ValueError("only a custom schedule takes a cron")
            return self
        problem = (
            "A custom schedule needs a cron."
            if self.cron is None
            else schedules.cron_problem(self.cron, hourly=True)
        )
        if problem is not None:
            raise ValueError(problem)
        return self

    def stored(self) -> dict[str, Any] | None:
        """What ``tool_activation.schedule`` keeps (``schedules`` reads it)."""
        return None if self.kind == "default" else {"cron": self.cron}


class ActivationOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_id: str
    name: str
    category: str
    tier: Literal["PRIMARY", "ADDON"]
    status: Literal["active", "paused"]
    pinned_version: str = Field(description="The minor version runs keep to: its newest released patch runs.")
    version: str | None = Field(
        description="The version a run uses now: the pinned minor's newest published release, else its newest "
        "imported one; null when the minor has none left."
    )
    recommendation_version: int
    activated_at: datetime
    updated_at: datetime
    params_schema: dict[str, Any] = Field(
        description="The JSON Schema of a run's params for the version that runs (its manifest's); {} when none runs."
    )
    schedule_default: str | None = Field(
        description="That version's cron for scheduled runs (the organisation's time zone); null: manual runs only."
    )
    schedule: ScheduleOut = Field(
        description="The tool's scheduled runs (ADR-0103); paused while the tool is."
    )


class ActivationChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "paused"] | None = Field(
        None,
        description="paused: its runs and its schedule stop until it is active again; a primary tool keeps "
        "its place.",
    )
    schedule: ScheduleIn | None = Field(None, description="The tool's schedule from now on.")

    @model_validator(mode="after")
    def _something(self) -> ActivationChange:
        if self.status is None and self.schedule is None:
            raise ValueError("give a status, a schedule or both")
        return self


class ActivationList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ActivationOut] = Field(description="By tool ID.")
    primary_cap: int = Field(description="How many primary tools the plan includes.")
    primary_used: int = Field(description="Primary activations, active or paused.")
    addons_free: bool = Field(description="Add-ons can be activated at no charge (until P8 brings billing).")
    sandbox_minutes_month: float = Field(
        description="Sandbox minutes the organisation's runs used this calendar month (UTC), to one decimal."
    )
    sandbox_minutes_quota: int = Field(
        description="Sandbox minutes the organisation's runs may use a calendar month (UTC); once they are used, "
        "runs are refused until the month ends (0: every run is refused)."
    )


# ---------------------------------------------------------------- versions


def pin_of(version: str) -> str:
    """The minor a release belongs to: ``1.4`` for ``1.4.2``."""
    found = SEMVER.fullmatch(version)
    if found is None or found.group(4):
        raise ValueError(f"not a release: {version!r}")
    return f"{int(found.group(1))}.{int(found.group(2))}"


def in_pin(version: str, pin: str) -> bool:
    found = SEMVER.fullmatch(version)
    return found is not None and not found.group(4) and f"{int(found.group(1))}.{int(found.group(2))}" == pin


async def pinned_release(session: AsyncSession, tool_id: str, pin: str) -> ToolVersion | None:
    """The pinned minor's newest published release, else its newest imported one; never a pre-release."""
    rows = (
        await session.scalars(
            select(ToolVersion).where(ToolVersion.tool_id == tool_id, ToolVersion.status.in_(ASSESSABLE))
        )
    ).all()
    for status in ASSESSABLE:
        candidates = [v for v in rows if v.status == status and in_pin(v.version, pin)]
        if candidates:
            return max(candidates, key=lambda v: semver_key(v.version))
    return None


# ---------------------------------------------------------------- reading


async def out(session: AsyncSession, activation: ToolActivation) -> ActivationOut:
    tool = await session.get(Tool, activation.tool_id)
    org = await session.get(Org, activation.org_id)
    release = await pinned_release(session, activation.tool_id, activation.pinned_version)
    manifest: dict[str, Any] = release.manifest if release is not None else {}
    category = str(manifest.get("category", ""))
    scheduled = schedules.plan(
        activation.schedule,
        activation.status,
        manifest if release is not None else None,
        org.business_profile if org is not None else None,
    )
    return ActivationOut(
        tool_id=activation.tool_id,
        name=tool.name if tool is not None else activation.tool_id,
        category=category,
        tier=activation.tier,  # type: ignore[arg-type]
        status=activation.status,  # type: ignore[arg-type]
        pinned_version=activation.pinned_version,
        version=release.version if release is not None else None,
        recommendation_version=activation.recommendation_version,
        activated_at=activation.activated_at,
        updated_at=activation.updated_at,
        params_schema=dict(manifest.get("params_schema") or {}),
        schedule_default=manifest.get("schedule_default"),
        schedule=ScheduleOut(
            kind=scheduled.kind, cron=scheduled.cron, timezone=scheduled.timezone, blocked=scheduled.blocked
        ),
    )


async def primary_used(session: AsyncSession, org_id: uuid.UUID, *, besides: str | None = None) -> int:
    query = select(func.count()).where(ToolActivation.org_id == org_id, ToolActivation.tier == PRIMARY)
    if besides is not None:
        query = query.where(ToolActivation.tool_id != besides)
    return int((await session.execute(query)).scalar_one())


async def listing(state: AppState, ctx: OrgContext) -> ActivationList:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        rows = (
            await s.scalars(
                select(ToolActivation)
                .where(ToolActivation.org_id == ctx.org_id)
                .order_by(ToolActivation.tool_id)
            )
        ).all()
        items = [await out(s, a) for a in rows]
        used = await primary_used(s, ctx.org_id)
        minutes = await sandbox_minutes_month(s, ctx.org_id)
    return ActivationList(
        items=items,
        primary_cap=await state.config.get_int(CAP),
        primary_used=used,
        addons_free=await state.config.get_bool(ADDONS_FREE),
        sandbox_minutes_month=minutes,
        sandbox_minutes_quota=await state.config.get_int(QUOTA),
    )


async def sandbox_minutes_month(session: AsyncSession, org_id: uuid.UUID) -> float:
    """The organisation's sandbox minutes this calendar month (UTC), summed and rounded by Postgres (ADR-0094)."""
    query = select(func.round(func.coalesce(func.sum(SandboxUsage.seconds), 0) / 60, 1)).where(
        SandboxUsage.org_id == org_id, SandboxUsage.ended_at >= MONTH_START
    )
    return float((await session.execute(query)).scalar_one())


# ---------------------------------------------------------------- activating


def _refuse(slug: str, detail: str) -> ProblemError:
    return ProblemError(409, slug=slug, detail=detail)


async def _lock(session: AsyncSession, org_id: uuid.UUID) -> None:
    """One change to an organisation's toolkit at a time, so two cannot both take the last primary place."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"activation:{org_id}"}
    )


async def _activation(session: AsyncSession, org_id: uuid.UUID, tool_id: str) -> ToolActivation | None:
    return (
        await session.scalars(
            select(ToolActivation)
            .where(ToolActivation.org_id == org_id, ToolActivation.tool_id == tool_id)
            .with_for_update()
        )
    ).first()


async def activate(state: AppState, ctx: OrgContext, body: ActivateIn) -> tuple[ActivationOut, Outcome]:
    """The activation, and whether it is new, changed or as it was. The caller forgets the organisation's
    entitlements after a change (ADR-0094), once this transaction has committed."""
    if ctx.org_status != "active":
        raise _refuse("org-not-active", "The organisation is not ready yet.")
    cap = await state.config.get_int(CAP)
    addons_free = await state.config.get_bool(ADDONS_FREE)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        await _lock(s, ctx.org_id)
        latest = (
            await s.scalars(
                select(ToolkitRecommendation)
                .where(ToolkitRecommendation.org_id == ctx.org_id)
                .order_by(ToolkitRecommendation.version.desc())
                .limit(1)
            )
        ).first()
        if latest is None:
            raise _refuse("no-recommendation", "There is no recommendation yet: ask for an assessment first.")
        item = next((i for i in latest.items if i["tool_id"] == body.tool_id), None)
        if item is None:
            raise ProblemError(404, slug="not-found", detail="The recommendation has no such tool.")
        status = item["status"]
        if status == "locked":
            raise _refuse("tool-locked", "The tool needs data the organisation does not have yet.")
        if status == "not_relevant":
            raise _refuse("tool-not-relevant", "The tool is not recommended for this business.")
        tier = PRIMARY if status == "primary" else ADDON
        if tier == ADDON and not addons_free:
            raise _refuse("addon-not-available", "Add-ons cannot be activated until billing arrives.")
        if tier == PRIMARY and await primary_used(s, ctx.org_id, besides=body.tool_id) >= cap:
            raise _refuse(
                "primary-cap-reached", f"The plan includes {cap} primary tools, and they are all activated."
            )
        pin = pin_of(item["version"])
        existing = await _activation(s, ctx.org_id, body.tool_id)
        if existing is not None and (existing.pinned_version, existing.tier, existing.status) == (
            pin,
            tier,
            "active",
        ):
            return await out(s, existing), "unchanged"
        previous = (
            {"pinned_version": existing.pinned_version, "tier": existing.tier, "status": existing.status}
            if existing is not None
            else None
        )
        now = datetime.now(UTC)
        if existing is None:
            activation = ToolActivation(
                id=uuid7(),
                org_id=ctx.org_id,
                tool_id=body.tool_id,
                pinned_version=pin,
                tier=tier,
                status="active",
                recommendation_version=latest.version,
                activated_by=f"user:{ctx.user.id}",
                activated_at=now,
                updated_at=now,
            )
            s.add(activation)
        else:
            activation = existing
            activation.pinned_version, activation.tier, activation.status = pin, tier, "active"
            activation.recommendation_version = latest.version
            activation.activated_by, activation.updated_at = f"user:{ctx.user.id}", now
        await audit.emit(
            s,
            actor=ctx.actor,
            action=ACTIVATED_ACTION,
            org_id=ctx.org_id,
            target_type="tool",
            target_id=body.tool_id,
            details={
                "pinned_version": pin,
                "tier": tier,
                "recommendation_version": latest.version,
                "previous": previous,
            },
        )
        await s.flush()
        return await out(s, activation), "created" if existing is None else "updated"


@dataclass(frozen=True)
class Changed:
    status: bool = False
    schedule: bool = False

    @property
    def anything(self) -> bool:
        return self.status or self.schedule


async def change(
    state: AppState, ctx: OrgContext, tool_id: str, body: ActivationChange
) -> tuple[ActivationOut, Changed]:
    """Pause a tool in the toolkit or resume it, set its schedule, and what that changed. Audited as ``tool.paused``
    or ``tool.resumed`` and ``tool.schedule_changed``. Once this transaction has committed, the caller forgets the
    organisation's entitlements after a status change (ADR-0094) and asks for its schedules' sync after any change
    (ADR-0103). Resuming checks neither the recommendation nor the plan: the tool kept its place."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        await _lock(s, ctx.org_id)
        existing = await _activation(s, ctx.org_id, tool_id)
        if existing is None:
            raise not_found("The tool is not in the organisation's toolkit.")
        now = datetime.now(UTC)
        status_changed = body.status is not None and existing.status != body.status
        if status_changed:
            previous = existing.status
            existing.status, existing.updated_at = cast(str, body.status), now
            await audit.emit(
                s,
                actor=ctx.actor,
                action=PAUSED_ACTION if body.status == "paused" else RESUMED_ACTION,
                org_id=ctx.org_id,
                target_type="tool",
                target_id=tool_id,
                details={
                    "previous": previous,
                    "tier": existing.tier,
                    "pinned_version": existing.pinned_version,
                },
            )
        wanted = body.schedule.stored() if body.schedule is not None else existing.schedule
        schedule_changed = body.schedule is not None and wanted != existing.schedule
        if schedule_changed:
            previous_schedule = existing.schedule
            existing.schedule, existing.updated_at = wanted, now
            await audit.emit(
                s,
                actor=ctx.actor,
                action=schedules.CHANGED_ACTION,
                org_id=ctx.org_id,
                target_type="tool",
                target_id=tool_id,
                details={
                    "previous": {"kind": schedules.kind_of(previous_schedule), **(previous_schedule or {})},
                    "schedule": {"kind": schedules.kind_of(wanted), **(wanted or {})},
                },
            )
        await s.flush()
        return await out(s, existing), Changed(status_changed, schedule_changed)
