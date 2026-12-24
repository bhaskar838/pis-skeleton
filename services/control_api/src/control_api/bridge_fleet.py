"""Every organisation's paired computers as DCS staff see them (P5-T8d, SPEC M-06, ADR-0170).

* ``GET /v1/admin/bridge/agents`` (``platform:bridge:read``): the computers paired now, a page at a time, filtered by
  organisation, state, version and how they stand with a release; beside them the whole fleet by state and by version.
  A computer is an ID, its system and its agent: never the name its owner gave it, nor what they called the folders
  and companies on it (counts per adapter alone). Staff who need more ask for break-glass access (ADR-0015).
* ``POST /v1/admin/bridge/agents/{agent_id}/revoke`` (``platform:bridge:write``): end a computer's pairing, for a reason
  from a fixed list. The relay closes its connection at once and takes its certificate no more; the agent forgets who it
  was. It is audited in the organisation's own chain, and the people who manage its sources are told. Pairing it again
  takes a new code from the organisation: staff cannot make one.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.bridge import NOTIFY_HOURS, OFFLINE_MINUTES, publish, source_managers
from control_api.deps import StaffContext
from control_api.models import BridgeAgent, Org
from control_api.notifications import notify
from control_api.state import AppState
from dcs_common.problem import not_found

REVOKED: Final = "bridge.agent_revoked"  # the owner's own action too (control_api.bridge)
REVOKED_NOTIFICATION: Final = "bridge.revoked"

State = Literal["online", "paused", "offline", "overdue"]
Phase = Literal[
    "waiting",
    "installed",
    "rolled_back",
    "refused_signature",
    "refused_hash",
    "refused_downgrade",
    "download_failed",
]
Reason = Literal["requested", "lost", "unsafe", "faulty"]
STATES: Final[tuple[State, ...]] = ("online", "paused", "offline", "overdue")
WHY: Final[dict[Reason, str]] = {
    "requested": "as your organisation asked",
    "lost": "because it was reported lost or stolen",
    "unsafe": "because its connection may no longer be safe",
    "faulty": "because the DCS Bridge on it was not working properly",
}


class FleetUpdate(BaseModel):
    version: str = Field(description="The release it was last offered")
    phase: Phase
    at: datetime


class FleetAgent(BaseModel):
    id: uuid.UUID
    org_id: uuid.UUID
    tenant_id: str
    org_name: str
    os: Literal["windows", "linux"]
    os_version: str = Field(description="As the system names itself; may be empty")
    architecture: Literal["amd64", "arm64"]
    version: str = Field(description="The agent's own version")
    state: State = Field(
        description="online; paused by its owner; offline: not heard for wheels.bridge_offline_minutes; overdue: not "
        "heard for wheels.bridge_offline_notify_hours"
    )
    last_seen_at: datetime
    paired_at: datetime
    adapters: dict[str, int] = Field(description="What its owner lets DCS read there: how many of each kind")
    running_jobs: int
    spool_bytes: int = Field(description="Read there and not yet with DCS")
    update: FleetUpdate | None = Field(description="How it stood with the last release it was offered")


class FleetVersion(BaseModel):
    version: str
    agents: int


class FleetOut(BaseModel):
    items: list[FleetAgent]
    next_cursor: str | None = None
    states: dict[State, int] = Field(description="Every paired computer, by state, whatever the filters")
    versions: list[FleetVersion] = Field(description="Every paired computer, by its agent's version")


class FleetFilter(BaseModel):
    """What M-06 filters by; each narrows the page, never the totals."""

    q: str | None = None
    org_id: uuid.UUID | None = None
    state: State | None = None
    version: str | None = None
    offered: str | None = None
    phase: Phase | None = None


class RevokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason = Field(
        description="requested: the organisation asked; lost: the computer was lost or stolen; unsafe: its certificate "
        "or the computer may be in other hands; faulty: its agent misbehaves"
    )


async def _state(state: AppState, now: datetime) -> ColumnElement[str]:
    """A paired computer's one state, as Postgres reads it; ``bridge.is_online`` is the same rule."""
    offline_after = timedelta(minutes=await state.config.get_int(OFFLINE_MINUTES))
    overdue_after = timedelta(hours=await state.config.get_int(NOTIFY_HOURS))
    return case(
        (BridgeAgent.last_seen_at <= now - max(overdue_after, offline_after), "overdue"),
        (BridgeAgent.last_seen_at <= now - offline_after, "offline"),
        (BridgeAgent.paused, "paused"),
        else_="online",
    )


def _update(agent: BridgeAgent) -> FleetUpdate | None:
    if agent.update_version is None or agent.update_phase is None or agent.update_at is None:
        return None
    return FleetUpdate.model_validate(
        {"version": agent.update_version, "phase": agent.update_phase, "at": agent.update_at}
    )


async def _totals(
    s: AsyncSession, standing: ColumnElement[str]
) -> tuple[dict[State, int], list[FleetVersion]]:
    paired = BridgeAgent.status == "active"
    # grouped by position: the expression's own parameters would be new ones in GROUP BY
    states = dict(
        (await s.execute(select(standing.label("state"), func.count()).where(paired).group_by("state")))
        .tuples()
        .all()
    )
    versions = await s.execute(
        select(BridgeAgent.version, func.count())
        .where(paired)
        .group_by(BridgeAgent.version)
        .order_by(func.count().desc(), BridgeAgent.version.desc())
    )
    return (
        {name: states.get(name, 0) for name in STATES},
        [FleetVersion(version=version, agents=count) for version, count in versions.tuples()],
    )


async def fleet(state: AppState, wanted: FleetFilter, cursor: uuid.UUID | None, limit: int) -> FleetOut:
    standing = await _state(state, datetime.now(UTC))
    stmt = (
        select(BridgeAgent, standing, Org.tenant_id, Org.name)
        .join(Org, Org.id == BridgeAgent.org_id)
        .where(BridgeAgent.status == "active")
    )
    if wanted.q:
        like = f"%{wanted.q.replace('%', '').replace('_', '')}%"
        stmt = stmt.where(Org.name.ilike(like) | Org.slug.ilike(like) | Org.tenant_id.ilike(like))
    if wanted.org_id:
        stmt = stmt.where(BridgeAgent.org_id == wanted.org_id)
    if wanted.state:
        stmt = stmt.where(standing == wanted.state)
    if wanted.version:
        stmt = stmt.where(BridgeAgent.version == wanted.version)
    if wanted.offered:
        stmt = stmt.where(BridgeAgent.update_version == wanted.offered)
    if wanted.phase:
        stmt = stmt.where(BridgeAgent.update_phase == wanted.phase)
    if cursor:
        stmt = stmt.where(BridgeAgent.id < cursor)
    async with state.db.platform_tx() as s:
        rows = (await s.execute(stmt.order_by(BridgeAgent.id.desc()).limit(limit + 1))).tuples().all()
        states, versions = await _totals(s, standing)
    return FleetOut(
        items=[
            FleetAgent.model_validate(
                {
                    "id": agent.id,
                    "org_id": agent.org_id,
                    "tenant_id": tenant_id,
                    "org_name": org_name,
                    "os": agent.os,
                    "os_version": agent.os_version,
                    "architecture": agent.architecture,
                    "version": agent.version,
                    "state": stands,
                    "last_seen_at": agent.last_seen_at,
                    "paired_at": agent.paired_at,
                    "adapters": Counter(r["adapter"] for r in agent.resources),
                    "running_jobs": agent.running_jobs,
                    "spool_bytes": agent.spool_bytes,
                    "update": _update(agent),
                }
            )
            for agent, stands, tenant_id, org_name in rows[:limit]
        ],
        next_cursor=str(rows[limit - 1][0].id) if len(rows) > limit else None,
        states=states,
        versions=versions,
    )


async def revoke(state: AppState, ctx: StaffContext, agent_id: uuid.UUID, reason: Reason) -> None:
    async with state.db.platform_tx() as s:
        agent = await s.get(BridgeAgent, agent_id, with_for_update=True)
        if agent is None or agent.status != "active":
            raise not_found()
        org = await s.get_one(Org, agent.org_id)
        # `revoked_by` names a person of the organisation: a staff member's name is the audit log's alone
        agent.status, agent.revoked_at = "revoked", datetime.now(UTC)
        await s.flush()
        await audit.emit(
            s,
            actor=ctx.actor,
            action=REVOKED,
            org_id=org.id,
            target_type="bridge_agent",
            target_id=str(agent_id),
            details={"hostname": agent.hostname, "reason": reason},
        )
        if org.status == "active":
            await notify(
                s,
                state.publisher,
                state.mailer,
                org_id=org.id,
                user_ids=await source_managers(s, org.id, state.policy),
                event_type=REVOKED_NOTIFICATION,
                payload={
                    "message": f"DCS ended the pairing of {agent.hostname}, {WHY[reason]}. DCS reads nothing more "
                    "there. To use it again, pair it with a new code on the DCS Bridge page.",
                    "agent_id": str(agent_id),
                },
                link="/sources/bridge",
            )
        tenant_id = org.tenant_id
    await publish(state.publisher, tenant_id, agent_id)
