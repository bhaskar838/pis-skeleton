"""Sync schedules and freshness of synced sources: an API's, a database's (P4-T6a, plan D6, ADR-0125; P5-T2a,
ADR-0154) and a paired machine's (P5-T8b, ADR-0164).

**A source's schedule.** ``source.schedule`` holds what its owner chose:

* null: the panel's default interval for its channel (SPEC §5.11: ``wheels.api_sync_minutes``, hourly;
  ``wheels.db_sync_minutes``, every six hours; a warehouse's, which charges for what it is asked,
  ``wheels.warehouse_sync_minutes``, once a day, ADR-0173; ``wheels.computer_sync_minutes``, once a day; a folder on
  a paired machine ``wheels.folder_sync_minutes``, hourly: a look costs it little, ADR-0168);
* ``{"every_minutes": n}``: its own interval;
* ``{"every_minutes": null}``: no scheduled syncs (a person still syncs it from S-08).

No interval that runs is shorter than the panel's ``wheels.min_sync_minutes`` (the stub plan's floor until P8 sets it
per tier), whether chosen or default. What Temporal holds (``plan``) is an interval schedule
``sync:<tenant>:<source>``, offset within the interval by a hash of the source's ID so an organisation's sources do
not all call their vendors in the same minute, overlap ``SKIP``, paused while the source is. A source that is deleted
or that DCS does not sync (files), an organisation that is not active and a schedule turned off have none. Each firing
starts ``ScheduledSyncWorkflow`` on queue ``control``: ``sources.scheduled_sync`` makes a queued run (trigger
``schedule``) where the source may sync now, and the workflow starts the sync as a child under the source's one sync ID.

**On a paired machine** (channel ``bridge``) an interval of whole days fires at night, between the panel's
``wheels.bridge_night_start_hour`` and ``..._end_hour`` in the organisation's time zone, spread within it by source:
reading Tally slows the people who work in it, and an office computer left on overnight is read while nobody does. For
one that was off, the run says how long the machine may still hold the job back for its office hours
(``HOLD_MINUTES``: ``wheels.bridge_hold_hours``); after that it is read, gently, in the day. A source read more often
than once a day holds nothing back, and a firing that finds its machine off or paused makes no run: the next is soon.
A summer time's hour is followed when the schedules are next synced.

``SourceSchedulesWorkflow`` makes Temporal match the sources, for one organisation or for all, so a change committed
here reaches Temporal even when Temporal was briefly out of reach: whatever changes a schedule asks it after committing
(``ask``), a change to the panel's intervals asks for everyone, and the control worker asks for everyone when it starts.

**Freshness.** A scheduled source's SLO is its interval times the panel's ``wheels.freshness_factor`` (twice, by
default): it is stale once its last sync that landed data (``source.last_sync_at``) is older than that. A source on a
paired machine counts as read once a day at most, for an office computer is off at night. S-01 and S-08
read ``view``, worked out when they ask. ``SourceFreshnessWorkflow``, every quarter of an hour, tells the members whose
role holds ``sources:write`` once per episode (``source.stale``, ``source.stale_notified_at``) and clears the mark when
a sync lands again; the organisation's channel carries ``source.status`` both times. A source never synced is
``unknown``, a paused one or one without a schedule ``off``: neither is told about.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.bridge import OFFLINE_MINUTES, away, has_tables, machine, unreadable
from control_api.consent import has_consent
from control_api.models import ConnectorVersion, Credential, Membership, Org, Source, SyncRun
from control_api.notifications import notify
from control_api.realtime import org_channel
from control_api.reauth import STATUS_EVENT, managers
from control_api.schedules import CATCHUP, keep, zone_of
from control_api.schemas import SourceFreshnessOut, SourceScheduleOut
from control_api.workflows.inputs import (
    END_SCHEDULED_SYNC_ACTIVITY,
    FRESHNESS_ACTIVITY,
    SCHEDULED_SYNC_ACTIVITY,
    SCHEDULED_SYNC_WORKFLOW,
    SOURCE_SCHEDULES_ALL_ID,
    SOURCE_SCHEDULES_KEY,
    SOURCE_SCHEDULES_SIGNAL,
    SOURCE_SCHEDULES_WORKFLOW,
    SYNC_SOURCE_SCHEDULES_ACTIVITY,
    EndScheduledSyncInput,
    FreshnessResult,
    ScheduledSync,
    ScheduledSyncInput,
    SourceSchedulesInput,
    sync_schedule_id,
)
from dcs_authz import Policy as RolePolicy
from dcs_authz import default_policy
from dcs_common import context
from dcs_common.ids import workflow_id
from dcs_contracts.connector_spec import WAREHOUSES
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    CONTROL_TASK_QUEUE,
    FOLDER_ADAPTERS,
    HOLD_MINUTES,
    OAUTH_TOKEN_KIND,
    READ_CHANNELS,
    SCHEDULE_TRIGGER,
    SOURCE_AUTH_KIND,
    SYNCED_CHANNELS,
    WEBHOOK_TRIGGER,
    sync_workflow_id,
)

if TYPE_CHECKING:
    from control_api.db import Database
    from control_api.mailer import Mailer
    from control_api.realtime import Publisher

log = logging.getLogger(__name__)

DEFAULT_KEY: Final = "wheels.api_sync_minutes"
DB_DEFAULT_KEY: Final = "wheels.db_sync_minutes"
WAREHOUSE_DEFAULT_KEY: Final = "wheels.warehouse_sync_minutes"
COMPUTER_DEFAULT_KEY: Final = "wheels.computer_sync_minutes"
FOLDER_DEFAULT_KEY: Final = "wheels.folder_sync_minutes"
NIGHT_START_KEY: Final = "wheels.bridge_night_start_hour"
NIGHT_END_KEY: Final = "wheels.bridge_night_end_hour"
HOLD_KEY: Final = "wheels.bridge_hold_hours"
MIN_KEY: Final = "wheels.min_sync_minutes"
FACTOR_KEY: Final = "wheels.freshness_factor"
CAP_KEY: Final = "wheels.max_concurrent_syncs"
ORG_BUSY: Final = "org_busy"  # the organisation's syncs are at the panel's cap
NO_TABLES: Final = "no_tables"  # a database whose owner has chosen no table yet
NOT_SHIPPED: Final = "connector_not_shipped"
SETTINGS: Final = frozenset(  # a change asks every source's schedule again
    {
        DEFAULT_KEY,
        DB_DEFAULT_KEY,
        WAREHOUSE_DEFAULT_KEY,
        COMPUTER_DEFAULT_KEY,
        FOLDER_DEFAULT_KEY,
        MIN_KEY,
        NIGHT_START_KEY,
        NIGHT_END_KEY,
    }
)
DAY_MINUTES: Final = 24 * 60
CHANGED_ACTION: Final = "source.schedule_changed"
STALE_EVENT: Final = "source.stale"
REFUSED: Final = "SourceSchedulesRefused"
RUN_TRIGGERS: Final = (SCHEDULE_TRIGGER, WEBHOOK_TRIGGER)  # the runs ``scheduled_sync`` makes
QUEUED_FOR: Final = timedelta(minutes=15)  # as the sync route: a queued run older than this never started
CREDENTIAL_KINDS: Final = (SOURCE_AUTH_KIND, OAUTH_TOKEN_KIND)

Kind = Literal["default", "custom", "off"]
State = Literal["fresh", "stale", "unknown", "off"]


async def syncs_under_way(s: AsyncSession, org_id: uuid.UUID) -> int:
    """The organisation's syncs running, or queued and still to start: what ``wheels.max_concurrent_syncs``
    caps. One over the Bridge takes no place: its own machine reads, one job at a time, and it may wait a day for that
    machine to be switched on. Counted under a lock on the organisation for the rest of the transaction, so two
    requests for different sources count one after the other and never both take the last place."""
    await s.execute(select(func.pg_advisory_xact_lock(int.from_bytes(org_id.bytes[:8], "big", signed=True))))
    count = await s.scalar(
        select(func.count())
        .select_from(SyncRun)
        .join(Source, Source.id == SyncRun.source_id)
        .where(
            SyncRun.org_id == org_id,
            Source.channel.in_(READ_CHANNELS),
            (SyncRun.status == "running")
            | ((SyncRun.status == "queued") & (SyncRun.created_at > _now() - QUEUED_FOR)),
        )
    )
    return int(count or 0)


async def shipped(s: AsyncSession, connector_id: str) -> bool:
    """Whether this release ships the connector: the acquire worker recorded a version of it that is active."""
    found = await s.scalar(
        select(ConnectorVersion.version)
        .where(ConnectorVersion.connector_id == connector_id, ConnectorVersion.status == "active")
        .limit(1)
    )
    return found is not None


@dataclass(frozen=True)
class Policy:
    """The panel's values: the default intervals, the shortest an owner may choose, the SLO's factor, and when and how
    a paired machine is read."""

    default_minutes: int = 60
    min_minutes: int = 60
    factor: int = 2
    db_minutes: int = 360
    computer_minutes: int = DAY_MINUTES
    night: tuple[int, int] = (1, 5)  # hours of the organisation's day
    hold_hours: int = 4
    offline_minutes: int = 5
    folder_minutes: int = 60
    warehouse_minutes: int = DAY_MINUTES

    def default_for(self, channel: str, reader: str | None = None) -> int:
        """``reader``: what reads the source (``reader_of``)."""
        if channel == BRIDGE_CHANNEL:
            return self.folder_minutes if reader in FOLDER_ADAPTERS else self.computer_minutes
        if channel == "database":
            return self.warehouse_minutes if reader in WAREHOUSES else self.db_minutes
        return self.default_minutes


async def policy_of(config: Any) -> Policy:
    """The panel's values now (``ConfigRegistry``: panel > env > default)."""
    return Policy(
        await config.get_int(DEFAULT_KEY),
        await config.get_int(MIN_KEY),
        await config.get_int(FACTOR_KEY),
        await config.get_int(DB_DEFAULT_KEY),
        await config.get_int(COMPUTER_DEFAULT_KEY),
        (await config.get_int(NIGHT_START_KEY), await config.get_int(NIGHT_END_KEY)),
        await config.get_int(HOLD_KEY),
        await config.get_int(OFFLINE_MINUTES),
        await config.get_int(FOLDER_DEFAULT_KEY),
        await config.get_int(WAREHOUSE_DEFAULT_KEY),
    )


def reader_of(source: Source) -> str | None:
    """What reads the source: the adapter on a paired machine, else its connector."""
    return (source.config or {}).get("adapter") or source.catalog_id


# ---------------------------------------------------------------- what a source's schedule is


def kind_of(choice: Mapping[str, Any] | None) -> Kind:
    if choice is None:
        return "default"
    return "custom" if choice.get("every_minutes") else "off"


def stored(kind: Kind, every_minutes: int | None) -> dict[str, Any] | None:
    """What ``source.schedule`` keeps for an owner's choice."""
    if kind == "default":
        return None
    return {"every_minutes": every_minutes if kind == "custom" else None}


def interval_of(
    choice: Mapping[str, Any] | None, policy: Policy, channel: str = "api", reader: str | None = None
) -> int | None:
    """The interval that runs, in minutes (None: no scheduled syncs): never below the panel's shortest."""
    kind = kind_of(choice)
    if kind == "off":
        return None
    if kind == "default":
        return max(policy.default_for(channel, reader), policy.min_minutes)
    return max(int((choice or {})["every_minutes"]), policy.min_minutes)


def _spread(source_id: str) -> int:
    return int.from_bytes(hashlib.sha256(source_id.encode()).digest()[:8], "big")


def offset_of(source_id: str, every_minutes: int) -> int:
    """Seconds into each interval the source syncs at: the same for a source every time, spread across sources."""
    return _spread(source_id) % (every_minutes * 60)


def at_night(channel: str, every_minutes: int) -> bool:
    """Whether the source is read at night: one on a paired machine, every so many whole days."""
    return channel == BRIDGE_CHANNEL and every_minutes % DAY_MINUTES == 0


def night_offset(source_id: str, every_minutes: int, night: tuple[int, int], zone: str, now: datetime) -> int:
    """Seconds into an interval of whole days (which begins at midnight UTC) that lie in the night of ``zone``: the
    same for a source every time, spread over the night and, for several days, over them. A night from an hour to the
    same hour is the whole day."""
    hours, spread = (night[1] - night[0]) % 24 or 24, _spread(source_id)
    behind = now.astimezone(ZoneInfo(zone)).utcoffset() or timedelta()
    at = night[0] * 3600 + spread % (hours * 3600) - int(behind.total_seconds())
    day = spread // (hours * 3600) % (every_minutes // DAY_MINUTES)
    return (day * DAY_MINUTES * 60 + at) % (every_minutes * 60)


@dataclass(frozen=True)
class Plan:
    """One source's schedule: what its owner chose, the interval that runs (None: no schedule), the offset within
    it and whether it is paused."""

    kind: Kind
    every_minutes: int | None
    offset_seconds: int = 0
    paused: bool = False


def plan(
    source_id: str,
    channel: str,
    status: str,
    choice: Mapping[str, Any] | None,
    policy: Policy,
    *,
    org_active: bool = True,
    zone: str = "UTC",
    now: datetime | None = None,
    reader: str | None = None,
) -> Plan:
    """``zone``: the organisation's time zone, for a source read at night; ``now`` says its offset from UTC."""
    kind = kind_of(choice)
    every = interval_of(choice, policy, channel, reader)
    if channel not in SYNCED_CHANNELS or status == "deleted" or not org_active or every is None:
        return Plan(kind, None)
    offset = (
        night_offset(source_id, every, policy.night, zone, now or _now())
        if at_night(channel, every)
        else offset_of(source_id, every)
    )
    return Plan(kind, every, offset, status == "paused")


# ---------------------------------------------------------------- freshness


@dataclass(frozen=True)
class Freshness:
    state: State
    slo_minutes: int | None = None
    stale_since: datetime | None = None


def freshness(
    status: str,
    every_minutes: int | None,
    last_sync_at: datetime | None,
    factor: int,
    now: datetime,
    channel: str = "api",
) -> Freshness:
    """Whether a source's data is as fresh as its schedule promises: stale once its last sync that landed data is
    older than its interval times ``factor``. An office computer is off at night: what one holds is promised by the
    day, however often DCS looks."""
    if every_minutes is None or status in ("paused", "deleted"):
        return Freshness("off")
    slo = (max(every_minutes, DAY_MINUTES) if channel == BRIDGE_CHANNEL else every_minutes) * factor
    if last_sync_at is None:
        return Freshness("unknown", slo)
    due = last_sync_at + timedelta(minutes=slo)
    return Freshness("stale", slo, due) if now > due else Freshness("fresh", slo)


def view(source: Source, policy: Policy, now: datetime) -> tuple[SourceScheduleOut, SourceFreshnessOut]:
    """S-01's and S-08's schedule and freshness of a synced source."""
    every = interval_of(source.schedule, policy, source.channel, reader_of(source))
    fresh = freshness(source.status, every, source.last_sync_at, policy.factor, now, source.channel)
    return (
        SourceScheduleOut(
            kind=kind_of(source.schedule),
            every_minutes=every,
            default_minutes=policy.default_for(source.channel, reader_of(source)),
            min_minutes=policy.min_minutes,
            paused=source.status == "paused",
        ),
        SourceFreshnessOut(
            state=fresh.state,
            slo_minutes=fresh.slo_minutes,
            last_sync_at=source.last_sync_at,
            stale_since=fresh.stale_since,
        ),
    )


# ---------------------------------------------------------------- keeping Temporal in step


def sync_id(tenant_id: str | None) -> str:
    return (
        workflow_id("source-schedules", tenant_id, SOURCE_SCHEDULES_KEY)
        if tenant_id
        else SOURCE_SCHEDULES_ALL_ID
    )


def run_workflow_id(tenant_id: str, source_id: str) -> str:
    """The workflow each firing starts (Temporal adds the firing's time)."""
    return workflow_id("sync-schedule", tenant_id, source_id)


def temporal_schedule(org_id: str, tenant_id: str, source_id: str, wanted: Plan) -> Any:
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleIntervalSpec,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )

    every = timedelta(minutes=wanted.every_minutes or 0)
    return Schedule(
        action=ScheduleActionStartWorkflow(
            SCHEDULED_SYNC_WORKFLOW,
            ScheduledSyncInput(org_id, tenant_id, source_id),
            id=run_workflow_id(tenant_id, source_id),
            task_queue=CONTROL_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=every, offset=timedelta(seconds=wanted.offset_seconds))]
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=CATCHUP),
        state=ScheduleState(paused=wanted.paused, note="paused with the source" if wanted.paused else None),
    )


async def apply(client: Any, org_id: str, tenant_id: str, source_id: str, wanted: Plan) -> str:
    """Makes the source's Temporal Schedule what ``wanted`` says: ``created``, ``updated``, ``deleted`` or
    ``absent``."""
    schedule = (
        None if wanted.every_minutes is None else temporal_schedule(org_id, tenant_id, source_id, wanted)
    )
    return await keep(client, sync_schedule_id(tenant_id, source_id), schedule, wanted.paused, owner="source")


async def plans_of(session: AsyncSession, org: Org, policy: Policy) -> list[tuple[str, Plan]]:
    """Every synced source of ``org`` with what its schedule should be; deleted ones too, so their schedules go."""
    rows = (
        await session.execute(
            select(
                Source.id,
                Source.channel,
                Source.status,
                Source.schedule,
                func.coalesce(Source.config["adapter"].astext, Source.catalog_id),
            )
            .where(Source.org_id == org.id, Source.channel.in_(SYNCED_CHANNELS))
            .order_by(Source.id)
        )
    ).all()
    active, zone = org.status == "active", zone_of(org.business_profile)
    return [
        (
            str(sid),
            plan(str(sid), channel, status, choice, policy, org_active=active, zone=zone, reader=reader),
        )
        for sid, channel, status, choice, reader in rows
    ]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class SourceScheduleActivities:
    """The control worker's side: the schedules kept in step, each firing's run, and the freshness sweep."""

    db: Database
    config: Any  # ConfigRegistry
    publisher: Publisher
    mailer: Mailer
    client: Callable[[], Any] | None = (
        None  # tests: a stand-in for Temporal's schedules; else this worker's client
    )
    roles: RolePolicy = field(default_factory=default_policy)

    def all(self) -> list[Any]:
        return [self.sync, self.scheduled_sync, self.end_scheduled_sync, self.freshness]

    def _client(self) -> Any:
        return self.client() if self.client is not None else activity.client()

    async def _orgs(self, inp: SourceSchedulesInput) -> list[tuple[uuid.UUID, str]]:
        if inp.tenant_id:
            return [(uuid.UUID(inp.org_id), inp.tenant_id)]
        async with self.db.platform_tx() as s:
            rows = await s.execute(
                select(Org.id, Org.tenant_id)
                .where(
                    Org.id.in_(select(Source.org_id).where(Source.channel.in_(SYNCED_CHANNELS)).distinct())
                )
                .order_by(Org.id)
            )
            return [(org_id, tenant_id) for org_id, tenant_id in rows.tuples() if tenant_id]

    @activity.defn(name=SYNC_SOURCE_SCHEDULES_ACTIVITY)
    async def sync(self, inp: SourceSchedulesInput) -> int:
        """Makes one organisation's schedules match its sources, or every organisation's; how many it checked."""
        client, policy, checked = self._client(), await policy_of(self.config), 0
        for n, (org_id, tenant_id) in enumerate(await self._orgs(inp)):
            context.tenant_id_var.set(tenant_id)
            async with self.db.org_tx(org_id, None) as s:
                org = await s.get(Org, org_id)
                if org is None or org.tenant_id != tenant_id:
                    raise ApplicationError(
                        "the organisation and the tenant do not match", type=REFUSED, non_retryable=True
                    )
                wanted = await plans_of(s, org, policy)
            done = [await apply(client, str(org_id), tenant_id, sid, p) for sid, p in wanted]
            checked += len(done)
            log.info(
                "source schedules synced",
                extra={"sources": len(done), "scheduled": sum(1 for _, p in wanted if p.every_minutes)},
            )
            activity.heartbeat(n)
        return checked

    @activity.defn(name=SCHEDULED_SYNC_ACTIVITY)
    async def scheduled_sync(self, inp: ScheduledSyncInput) -> ScheduledSync:
        """A firing or a webhook micro-batch: a queued run (trigger ``schedule`` or ``webhook``) where the source may
        sync now, or why it syncs nothing. The same rules as a person's sync (``connectors.sync``), without a person:
        nothing is audited, the run is the record."""
        context.tenant_id_var.set(inp.tenant_id)
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        if inp.trigger not in RUN_TRIGGERS:
            raise ApplicationError("a trigger this activity does not make", type=REFUSED, non_retryable=True)
        async with self.db.org_tx(org_id, None) as s:
            org = await s.get(Org, org_id)
            if org is None or org.tenant_id != inp.tenant_id:
                raise ApplicationError(
                    "the organisation and the tenant do not match", type=REFUSED, non_retryable=True
                )
            if org.status != "active":
                return ScheduledSync(reason="org_not_active")
            source = (
                await s.execute(
                    select(Source).where(Source.id == source_id, Source.org_id == org_id).with_for_update()
                )
            ).scalar_one_or_none()
            if source is None or source.channel not in SYNCED_CHANNELS:
                return ScheduledSync(reason="source_deleted")
            if source.status != "active":  # paused, waiting for a sign-in, in error or deleted
                return ScheduledSync(reason=f"source_{source.status}")
            tables = has_tables(source)
            if tables and not (source.config or {}).get("tables"):
                return ScheduledSync(reason=NO_TABLES)
            if not await has_consent(s, org_id):
                return ScheduledSync(reason="no_consent")
            over_bridge = source.channel == BRIDGE_CHANNEL
            why = await (unreadable(s, org_id, source.config) if over_bridge else self._unready(s, source))
            if why is None and over_bridge and tables and not await shipped(s, source.catalog_id or ""):
                why = NOT_SHIPPED  # the engine's connector says how its tables become streams
            stats = await self._held_back(source) if over_bridge and why is None else {}
            if why is None and over_bridge and not stats[HOLD_MINUTES]:
                why = await self._away(s, source)
            if why is not None:
                return ScheduledSync(reason=why)
            busy = await s.scalar(
                select(SyncRun.id)
                .where(
                    SyncRun.org_id == org_id,
                    SyncRun.source_id == source_id,
                    (SyncRun.status == "running")
                    | ((SyncRun.status == "queued") & (SyncRun.created_at > _now() - QUEUED_FOR)),
                )
                .limit(1)
            )
            if busy is not None:
                return ScheduledSync(reason="sync_running")
            if not over_bridge and await syncs_under_way(s, org_id) >= await self.config.get_int(CAP_KEY):
                return ScheduledSync(reason=ORG_BUSY)  # the next firing tries again; webhooks wait
            run = SyncRun(
                org_id=org_id,
                source_id=source_id,
                trigger=inp.trigger,
                status="queued",
                stats=stats,
                workflow_id=sync_workflow_id(inp.tenant_id, inp.source_id),
            )
            s.add(run)
            await s.flush()
            return ScheduledSync(sync_run_id=str(run.id))

    async def _unready(self, s: AsyncSession, source: Source) -> str | None:
        """Why the acquire worker cannot read an API's or a database source now: its connector or its credential."""
        if not await shipped(s, source.catalog_id or ""):
            return NOT_SHIPPED
        held = await s.scalar(
            select(Credential.id).where(
                Credential.org_id == source.org_id,
                Credential.source_id == source.id,
                Credential.kind.in_(CREDENTIAL_KINDS),
            )
        )
        return "credential_missing" if held is None else None

    async def _held_back(self, source: Source) -> dict[str, int]:
        """How long the machine may hold the job back for its office hours: only a source read at night waits."""
        policy = await policy_of(self.config)
        every = interval_of(source.schedule, policy, source.channel, reader_of(source))
        night = every is not None and at_night(source.channel, every)
        return {HOLD_MINUTES: policy.hold_hours * 60 if night else 0}

    async def _away(self, s: AsyncSession, source: Source) -> str | None:
        """Why the source's machine would not answer now. One read by day is not waited for: the next firing is soon,
        and a computer that is off every evening would leave a run a night that failed."""
        config = source.config or {}
        agent, _ = await machine(
            s, source.org_id, uuid.UUID(config["agent_id"]), uuid.UUID(config["resource_id"])
        )
        offline_after = timedelta(minutes=await self.config.get_int(OFFLINE_MINUTES))
        return away(agent, offline_after, _now()) if agent is not None else None

    @activity.defn(name=END_SCHEDULED_SYNC_ACTIVITY)
    async def end_scheduled_sync(self, inp: EndScheduledSyncInput) -> bool:
        """A queued run whose sync never started (another sync of the source ran): ``cancelled`` with the reason."""
        context.tenant_id_var.set(inp.tenant_id)
        org_id = uuid.UUID(inp.org_id)
        async with self.db.org_tx(org_id, None) as s:
            ended = await s.execute(
                update(SyncRun)
                .where(
                    SyncRun.id == uuid.UUID(inp.sync_run_id),
                    SyncRun.org_id == org_id,
                    SyncRun.status == "queued",
                )
                .values(status="cancelled", finished_at=_now(), error={"code": inp.reason})
            )
            return bool(getattr(ended, "rowcount", 0))

    @activity.defn(name=FRESHNESS_ACTIVITY)
    async def freshness(self) -> FreshnessResult:
        """Every scheduled source checked: newly stale ones' managers told once, fresh ones' marks cleared."""
        policy, now = await policy_of(self.config), _now()
        async with self.db.platform_tx() as s:
            orgs = (
                await s.execute(
                    select(Org.id, Org.tenant_id)
                    .where(
                        Org.status == "active",
                        Org.id.in_(
                            select(Source.org_id)
                            .where(Source.channel.in_(SYNCED_CHANNELS), Source.status != "deleted")
                            .distinct()
                        ),
                    )
                    .order_by(Org.id)
                )
            ).all()
        checked = stale = fresh = 0
        for org_id, tenant_id in orgs:
            if not tenant_id:
                continue
            context.tenant_id_var.set(tenant_id)
            changed: list[tuple[str, str]] = []
            # the platform's scope: a notification is read back after its insert, which the org's scope alone refuses
            async with self.db.platform_tx() as s:
                sources = (
                    await s.scalars(
                        select(Source)
                        .where(
                            Source.org_id == org_id,
                            Source.channel.in_(SYNCED_CHANNELS),
                            Source.status != "deleted",
                        )
                        .order_by(Source.id)
                        .with_for_update()
                    )
                ).all()
                people: list[uuid.UUID] | None = None
                for source in sources:
                    checked += 1
                    every = interval_of(source.schedule, policy, source.channel, reader_of(source))
                    found = freshness(
                        source.status, every, source.last_sync_at, policy.factor, now, source.channel
                    )
                    if found.state == "stale" and source.stale_notified_at is None:
                        source.stale_notified_at = now
                        if people is None:
                            people = await self._managers(s, org_id)
                        await self._tell(s, org_id, source, found, people)
                        changed.append((str(source.id), source.status))
                        stale += 1
                    elif found.state != "stale" and source.stale_notified_at is not None:
                        source.stale_notified_at = None
                        changed.append((str(source.id), source.status))
                        fresh += 1
            for source_id, status in changed:
                await self._publish(tenant_id, source_id, status)
            activity.heartbeat(checked)
        if stale or fresh:
            log.info("source freshness swept", extra={"checked": checked, "stale": stale, "fresh": fresh})
        return FreshnessResult(checked, stale, fresh)

    async def _managers(self, s: AsyncSession, org_id: uuid.UUID) -> list[uuid.UUID]:
        return list(
            (
                await s.scalars(
                    select(Membership.user_id)
                    .where(
                        Membership.org_id == org_id,
                        Membership.role.in_(managers(self.roles)),
                        Membership.status == "active",
                    )
                    .order_by(Membership.user_id)
                )
            ).all()
        )

    async def _tell(
        self, s: AsyncSession, org_id: uuid.UUID, source: Source, found: Freshness, people: list[uuid.UUID]
    ) -> None:
        hours = (found.slo_minutes or 0) / 60
        span = f"{hours:g} hours" if hours != 1 else "an hour"
        await notify(
            s,
            self.publisher,
            self.mailer,
            org_id=org_id,
            user_ids=people,
            event_type=STALE_EVENT,
            payload={
                "message": f"{source.name} has not synced for more than {span}, so its data may be out of date. "
                "Its runs say why.",
                "source_id": str(source.id),
            },
            link=f"/sources/{source.id}",
        )

    async def _publish(self, tenant_id: str, source_id: str, status: str) -> None:
        try:
            await self.publisher.publish(
                org_channel(tenant_id), {"type": STATUS_EVENT, "source_id": source_id, "status": status}
            )
        except Exception:  # noqa: BLE001 - the database is the record; events only spare polling
            log.warning("could not publish the source's status")


# ---------------------------------------------------------------- asking for a sync


async def request(workflows: Any, org: tuple[uuid.UUID, str] | None = None) -> str:
    """Ask for one organisation's source schedules to be synced (``org``: its ID and tenant), or everyone's
    (signal-with-start): it runs now, or once more after the one running."""
    inp = SourceSchedulesInput(str(org[0]), org[1]) if org is not None else SourceSchedulesInput()
    wf_id = sync_id(org[1] if org is not None else None)
    await workflows.signal_with_start(
        SOURCE_SCHEDULES_WORKFLOW,
        inp,
        workflow_id=wf_id,
        signal=SOURCE_SCHEDULES_SIGNAL,
        signal_arg=SCHEDULE_TRIGGER,
        task_queue=CONTROL_TASK_QUEUE,
    )
    return wf_id


async def ask(workflows: Any, org: tuple[uuid.UUID, str] | None = None) -> bool:
    """For routes whose change is committed: asks for a sync, and logs instead of failing when Temporal cannot be
    reached. The change stands; the next sync (at the latest when the control worker starts) catches Temporal up."""
    try:
        await request(workflows, org)
    except Exception as exc:  # noqa: BLE001 - whatever the client raised, the committed change must not fail
        log.warning("source schedules not synced", extra={"error": type(exc).__name__})
        return False
    return True
