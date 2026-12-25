"""The Bridge in the control plane (P5-T3b, plan D5 and D6, ADR-0158): pairing codes, the agents an organisation has
paired, and revoking one.

* ``POST /v1/bridge/pairing-codes`` (``sources:write``): a code of eight characters, without the ones people mix up,
  that pairs one machine within ``wheels.bridge_pairing_minutes``. It is returned in that answer only; Postgres keeps an
  HMAC of it under the deployment's ``bridge_pairing_key``, so whoever reads the table cannot try codes against it.
  An organisation has at most ``MAX_OPEN`` codes at a time (an IT department pairs several machines at once).
* ``GET /v1/bridge/agents`` (``sources:read``): the agents not revoked, each online while the relay has heard it within
  ``wheels.bridge_offline_minutes``, and what its owner lets DCS read on that machine.
* ``POST /v1/bridge/agents/{id}/companies`` (``sources:write``): the companies open in Tally there now
  (``control_api.bridge_sources``, which makes them, folders and databases sources; ADR-0164, ADR-0168, ADR-0178).
* ``DELETE /v1/bridge/agents/{id}`` (``sources:write``): the agent is revoked, for good. Postgres tells every relay
  replica in the same moment (migration 0028's trigger); the one holding its stream closes it, and its certificate
  opens nothing from then on. A machine is used again by pairing it again.

The relay (``services/bridge_relay``, Go) pairs machines and keeps ``bridge_agent`` current; nothing here talks to it.

``BridgeSweepWorkflow``, every minute, on queue ``control``: moves what the relay did into the organisation's audit log
(``bridge_event``: the relay cannot write the hash chain) and tells its channel; tells the people who manage sources
once when an agent has been offline for ``wheels.bridge_offline_notify_hours``; and deletes pairing codes a week after
they ended, the counts of tries two hours after their hour began, and jobs (ADR-0160) after ``wheels.bridge_job_days``.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity

from control_api import audit
from control_api.db import Database
from control_api.deps import OrgContext
from control_api.mailer import Mailer
from control_api.models import (
    BridgeAgent,
    BridgeEvent,
    BridgeJob,
    BridgePairing,
    BridgePairingTry,
    Membership,
    Org,
    Source,
)
from control_api.notifications import notify
from control_api.realtime import Publisher, org_channel
from control_api.reauth import managers
from control_api.schemas import BridgeAgentOut, BridgePairingCodeOut, BridgeResourceOut
from control_api.state import AppState
from control_api.workflows.inputs import BRIDGE_SWEEP_ACTIVITY, BridgeSwept
from dcs_authz import Policy, default_policy
from dcs_common import context
from dcs_common.ids import uuid7
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import BRIDGE_CHANNEL, FOLDER_ADAPTERS, TABLE_ADAPTERS

log = logging.getLogger(__name__)

# As the contract's PairRequest reads them: no 0, 1, I, L or O (contracts/bridge/v1/bridge.proto).
CODE_ALPHABET: Final = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH: Final = 8
CODE_INFO: Final = b"dcs:v1:bridge-pairing-code|"
MAX_OPEN: Final = 20

CODE_MINUTES: Final = "wheels.bridge_pairing_minutes"
OFFLINE_MINUTES: Final = "wheels.bridge_offline_minutes"
NOTIFY_HOURS: Final = "wheels.bridge_offline_notify_hours"
JOB_DAYS: Final = "wheels.bridge_job_days"

AGENT_EVENT: Final = "bridge.agent"  # on the organisation's channel: an agent changed, read it again
OFFLINE_NOTIFICATION: Final = "bridge.offline"
AUDITED: Final = {
    "paired": "bridge.agent_paired",
    "certificate_renewed": "bridge.certificate_renewed",
    "updated": "bridge.agent_updated",  # it connected with another version (ADR-0169)
    "update_rolled_back": "bridge.update_rolled_back",
}
KEEP_CODES: Final = timedelta(days=7)
KEEP_TRIES: Final = timedelta(hours=2)
SWEEP_AT_ONCE: Final = 500


def _now() -> datetime:
    return datetime.now(UTC)


# ----------------------------------------------------------------------------------------------- pairing codes
def new_code() -> str:
    """About 40 bits. Guessing is held back by the relay (a few tries an hour per address), not by the code alone."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def code_hmac(key: bytes, code: str) -> bytes:
    """What Postgres keeps of a code; the relay computes the same (``contracts/examples/bridge/pairing.json``)."""
    return hmac.new(key, CODE_INFO + code.encode(), hashlib.sha256).digest()


def pairing_key(state: AppState) -> bytes:
    key = state.settings.bridge_pairing_key.get_secret_value()
    if not key:
        raise ProblemError(
            503, slug="bridge-unavailable", detail="The DCS Bridge is not set up on this deployment yet."
        )
    return key.encode()


def org_active(ctx: OrgContext) -> None:
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to connect sources."
        )


async def create_pairing_code(state: AppState, ctx: OrgContext) -> BridgePairingCodeOut:
    org_active(ctx)
    key = pairing_key(state)
    now = _now()
    expires = now + timedelta(minutes=await state.config.get_int(CODE_MINUTES))
    code, pairing_id = new_code(), uuid7()
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        # one organisation's codes are counted and added one request at a time
        await session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(f"bridge:{ctx.org_id}", 0)))
        )
        waiting = await session.scalar(
            select(func.count())
            .select_from(BridgePairing)
            .where(
                BridgePairing.org_id == ctx.org_id,
                BridgePairing.used_at.is_(None),
                BridgePairing.expires_at > now,
            )
        )
        if (waiting or 0) >= MAX_OPEN:
            raise ProblemError(
                409,
                slug="too-many-pairing-codes",
                detail=f"{MAX_OPEN} pairing codes are waiting to be used. Use one, or wait until they expire.",
            )
        session.add(
            BridgePairing(
                id=pairing_id,
                org_id=ctx.org_id,
                created_by=ctx.user.id,
                code_hmac=code_hmac(key, code),
                created_at=now,
                expires_at=expires,
            )
        )
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="bridge.pairing_code_created",
            org_id=ctx.org_id,
            target_type="bridge_pairing",
            target_id=str(pairing_id),
            details={"expires_at": expires.isoformat()},
        )
    return BridgePairingCodeOut(id=pairing_id, code=code, expires_at=expires)


# ------------------------------------------------------------------------------------------------------ agents
def is_online(agent: BridgeAgent, offline_after: timedelta, now: datetime) -> bool:
    return agent.status == "active" and agent.last_seen_at > now - offline_after


def agent_out(
    agent: BridgeAgent,
    offline_after: timedelta,
    overdue_after: timedelta,
    now: datetime,
    held: Mapping[str, uuid.UUID] | None = None,
) -> BridgeAgentOut:
    """``held``: what the organisation's sources read already (``read_already``)."""
    return BridgeAgentOut(
        id=agent.id,
        hostname=agent.hostname,
        os=agent.os,
        os_version=agent.os_version,
        architecture=agent.architecture,
        version=agent.version,
        online=is_online(agent, offline_after, now),
        overdue=agent.last_seen_at <= now - overdue_after,
        paused=agent.paused,
        last_seen_at=agent.last_seen_at,
        paired_at=agent.paired_at,
        resources=[
            BridgeResourceOut.model_validate({**r, "source_id": (held or {}).get(str(r["id"]))})
            for r in agent.resources
        ],
    )


def away(agent: BridgeAgent, offline_after: timedelta, now: datetime) -> str | None:
    """Why the machine would not answer now, as a run's reason; None: it would."""
    if not is_online(agent, offline_after, now):
        return "agent_offline"
    return "agent_paused" if agent.paused else None


async def machine(
    session: AsyncSession, org_id: uuid.UUID, agent_id: uuid.UUID, resource_id: uuid.UUID
) -> tuple[BridgeAgent | None, dict[str, Any] | None]:
    """The paired machine, and what its owner lets DCS read there as ``resource_id``; None for what is not there (any
    more)."""
    agent = await session.scalar(
        select(BridgeAgent).where(
            BridgeAgent.id == agent_id, BridgeAgent.org_id == org_id, BridgeAgent.status == "active"
        )
    )
    offered = agent.resources if agent is not None else []
    return agent, next((r for r in offered if r["id"] == str(resource_id)), None)


def has_tables(source: Source) -> bool:
    """Whether the source reads tables its owner chooses: a database DCS signs in to itself, or one that a paired
    machine reads (ADR-0178), itself or through a driver there (ADR-0180)."""
    return source.channel == "database" or (
        source.channel == BRIDGE_CHANNEL and (source.config or {}).get("adapter") in TABLE_ADAPTERS
    )


def subject_of(config: Mapping[str, Any]) -> str | None:
    """What one source alone reads: a company, by its GUID, whatever machine it is on, or a folder or a database as one
    machine offers it."""
    if config.get("adapter") in (*FOLDER_ADAPTERS, *TABLE_ADAPTERS):
        return str(config["resource_id"])
    guid = ((config.get("settings") or {}).get("company") or {}).get("guid")
    return guid if isinstance(guid, str) else None


async def read_already(session: AsyncSession, ctx: OrgContext) -> dict[str, uuid.UUID]:
    """What this organisation's sources read on its machines (``subject_of``), and the source of each."""
    rows = await session.execute(
        select(Source.id, Source.config).where(
            Source.org_id == ctx.org_id, Source.channel == BRIDGE_CHANNEL, Source.status != "deleted"
        )
    )
    return {what: source_id for source_id, config in rows.tuples() if (what := subject_of(config or {}))}


async def unreadable(session: AsyncSession, org_id: uuid.UUID, config: Mapping[str, Any]) -> str | None:
    """Why no machine can read the source of this ``config`` now, as a run's reason; None: one can be asked. A machine
    that is off is asked: it answers once it is on."""
    agent, resource = await machine(
        session, org_id, uuid.UUID(config["agent_id"]), uuid.UUID(config["resource_id"])
    )
    if agent is None:
        return "agent_revoked"
    return None if resource is not None else "resource_not_offered"


async def list_agents(state: AppState, ctx: OrgContext) -> list[BridgeAgentOut]:
    offline_after = timedelta(minutes=await state.config.get_int(OFFLINE_MINUTES))
    overdue_after = timedelta(hours=await state.config.get_int(NOTIFY_HOURS))
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        agents = (
            await session.scalars(
                select(BridgeAgent)
                .where(BridgeAgent.org_id == ctx.org_id, BridgeAgent.status == "active")
                .order_by(BridgeAgent.paired_at, BridgeAgent.id)
            )
        ).all()
        held = await read_already(session, ctx)
        now = _now()
        return [agent_out(a, offline_after, overdue_after, now, held) for a in agents]


async def revoke_agent(state: AppState, ctx: OrgContext, agent_id: uuid.UUID) -> None:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        agent = (
            await session.execute(
                select(BridgeAgent)
                .where(BridgeAgent.id == agent_id, BridgeAgent.org_id == ctx.org_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if agent is None or agent.status != "active":
            raise not_found()
        agent.status, agent.revoked_at, agent.revoked_by = "revoked", _now(), ctx.user.id
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="bridge.agent_revoked",
            org_id=ctx.org_id,
            target_type="bridge_agent",
            target_id=str(agent_id),
            details={"hostname": agent.hostname},
        )
    await publish(state.publisher, ctx.tenant_id, agent_id)


async def source_managers(session: AsyncSession, org_id: uuid.UUID, policy: Policy) -> list[uuid.UUID]:
    """The organisation's people who hear about its computers: the active members who manage sources."""
    people = await session.scalars(
        select(Membership.user_id)
        .where(
            Membership.org_id == org_id,
            Membership.role.in_(managers(policy)),
            Membership.status == "active",
        )
        .order_by(Membership.user_id)
    )
    return list(people)


async def publish(publisher: Publisher, tenant_id: str, agent_id: uuid.UUID) -> None:
    try:
        await publisher.publish(org_channel(tenant_id), {"type": AGENT_EVENT, "agent_id": str(agent_id)})
    except Exception:  # noqa: BLE001 - the database is the record; events only spare polling
        log.warning("could not publish the agent's change")


# --------------------------------------------------------------------------------------------------- the sweep
@dataclass
class BridgeActivities:
    db: Database
    config: Any  # ConfigRegistry
    publisher: Publisher
    mailer: Mailer
    policy: Policy = field(default_factory=default_policy)

    def all(self) -> list[Any]:
        return [self.sweep]

    @activity.defn(name=BRIDGE_SWEEP_ACTIVITY)
    async def sweep(self) -> BridgeSwept:
        audited = await self._audit()
        told = await self._offline()
        await self._tidy()
        if audited or told:
            log.info("bridge swept", extra={"audited": audited, "offline": told})
        return BridgeSwept(audited, told)

    async def _audit(self) -> int:
        """The relay's events into the audit log, oldest first, each deleted in the transaction that writes it: two
        sweeps at once cannot write one twice, since the second waits for the first's deletion and finds nothing."""
        done: list[tuple[str | None, uuid.UUID]] = []
        oldest = select(BridgeEvent.id).order_by(BridgeEvent.id).limit(SWEEP_AT_ONCE)
        async with self.db.platform_tx() as s:
            events = sorted(
                await s.scalars(
                    delete(BridgeEvent)
                    .where(BridgeEvent.id.in_(oldest))
                    .returning(BridgeEvent)
                    .execution_options(synchronize_session=False)
                ),
                key=lambda event: event.id,
            )
            tenants: dict[uuid.UUID, str | None] = {}
            for event in events:
                if event.org_id not in tenants:
                    tenants[event.org_id] = await s.scalar(
                        select(Org.tenant_id).where(Org.id == event.org_id)
                    )
                await audit.emit(
                    s,
                    actor=audit.Actor("system", "bridge-relay", ip=str(event.ip) if event.ip else None),
                    action=AUDITED[event.kind],
                    org_id=event.org_id,
                    target_type="bridge_agent",
                    target_id=str(event.agent_id),
                    details={**event.details, "at": event.at.isoformat()},
                )
                done.append((tenants[event.org_id], event.agent_id))
        for tenant_id, agent_id in done:
            if tenant_id:
                await publish(self.publisher, tenant_id, agent_id)
        return len(done)

    async def _offline(self) -> int:
        """Agents gone for a day, by the panel's figure: their managers told once per episode, which ends when the
        agent is heard again."""
        hours = int(await self.config.get_int(NOTIFY_HOURS))
        limit = _now() - timedelta(hours=hours)
        told = 0
        # the platform's scope: a notification is read back after its insert, which the org's scope alone refuses
        async with self.db.platform_tx() as s:
            back = (
                await s.scalars(
                    select(BridgeAgent)
                    .where(BridgeAgent.offline_notified_at.isnot(None), BridgeAgent.last_seen_at > limit)
                    .with_for_update(of=BridgeAgent, skip_locked=True)
                )
            ).all()
            for agent in back:
                agent.offline_notified_at = None
            gone = (
                await s.execute(
                    select(BridgeAgent, Org.tenant_id)
                    .join(Org, Org.id == BridgeAgent.org_id)
                    .where(
                        BridgeAgent.status == "active",
                        BridgeAgent.last_seen_at <= limit,
                        BridgeAgent.offline_notified_at.is_(None),
                        Org.status == "active",
                    )
                    .order_by(BridgeAgent.id)
                    .limit(SWEEP_AT_ONCE)
                    .with_for_update(of=BridgeAgent, skip_locked=True)
                )
            ).all()
            for agent, tenant_id in gone:
                context.tenant_id_var.set(tenant_id)
                agent.offline_notified_at = _now()
                await self._tell(s, agent, hours)
                told += 1
        return told

    async def _tell(self, s: AsyncSession, agent: BridgeAgent, hours: int) -> None:
        span = f"{hours} hours" if hours != 1 else "an hour"
        await notify(
            s,
            self.publisher,
            self.mailer,
            org_id=agent.org_id,
            user_ids=await source_managers(s, agent.org_id, self.policy),
            event_type=OFFLINE_NOTIFICATION,
            payload={
                "message": f"The DCS Bridge on {agent.hostname} has not connected for more than {span}, so what it "
                "reads is not up to date. Check that the computer is on and connected to the internet.",
                "agent_id": str(agent.id),
            },
            link="/sources/bridge",
        )

    async def _tidy(self) -> None:
        now = _now()
        old_jobs = now - timedelta(days=int(await self.config.get_int(JOB_DAYS)))
        async with self.db.platform_tx() as s:
            await s.execute(delete(BridgePairing).where(BridgePairing.expires_at < now - KEEP_CODES))
            await s.execute(delete(BridgePairingTry).where(BridgePairingTry.hour < now - KEEP_TRIES))
            # one past its deadline too, whatever its status says: nobody waits for it any more
            await s.execute(
                delete(BridgeJob).where(BridgeJob.created_at < old_jobs, BridgeJob.deadline < now)
            )
