"""Scheduled tool runs (P3-T7d1, plan D11, ADR-0103): a Temporal Schedule per activation.

An activation's ``schedule`` column holds what the organisation chose:

* null: the tool's default, the ``schedule_default`` of the release that runs (a new release may change it);
* ``{"cron": "<five fields>"}``: its own, at most once an hour (the minute is one number);
* ``{"cron": null}``: no scheduled runs.

What Temporal holds (``plan``) is that cron in the organisation's time zone (its business profile's, else UTC), paused
while the tool is, for a release that runs with its default parameters. A tool whose parameters must be given, a
release with none left in its minor, a default cron outside the five fields' ranges, and an organisation that is not
active have no schedule. Each firing starts ``ScheduledToolRunWorkflow`` on the tool runner, which runs the release
that runs then (``dcs_contracts.workflows``).

``ToolSchedulesWorkflow`` makes Temporal match the toolkit, for one organisation or for all of them, so a change
committed here reaches Temporal even when Temporal was briefly out of reach: whatever changes a schedule asks it after
committing (``ask``), and the control worker asks for every organisation's when it starts.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
from typing import Any, Final, Literal, cast
from zoneinfo import available_timezones

from jsonschema.exceptions import SchemaError
from referencing.exceptions import Unresolvable
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.db import Database
from control_api.models import Org, ToolActivation, ToolVersion
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_common.ids import workflow_id
from dcs_contracts.tool_manifest import ToolManifest, params_errors
from dcs_contracts.workflows import (
    CONTROL_TASK_QUEUE,
    SCHEDULE_TRIGGER,
    SCHEDULED_RUN_WORKFLOW,
    SCHEDULES_ALL_ID,
    SCHEDULES_KEY,
    SYNC_SCHEDULES_ACTIVITY,
    SYNC_SCHEDULES_SIGNAL,
    TOOL_SCHEDULES_WORKFLOW,
    TOOLS_TASK_QUEUE,
    ScheduledRunInput,
    ToolSchedulesInput,
    tool_schedule_id,
)

log = logging.getLogger(__name__)

Kind = Literal["default", "custom", "off"]
Blocked = Literal["needs_params", "invalid_cron"]
CHANGED_ACTION: Final = "tool.schedule_changed"
CATCHUP: Final = timedelta(minutes=10)  # a firing missed for longer (Temporal or the runner down) is skipped
REFUSED: Final = "ToolSchedulesRefused"
UTC: Final = "UTC"
MAX_CRON: Final = 64
# minute, hour, day of the month, month, day of the week (0 is Sunday): the five numeric fields the manifest allows
FIELDS: Final = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of the month", 1, 31),
    ("month", 1, 12),
    ("day of the week", 0, 6),
)
PART: Final = re.compile(r"(\*|(\d{1,2})(?:-(\d{1,2}))?)(?:/(\d{1,2}))?")


# ---------------------------------------------------------------- cron


def cron_problem(cron: str, *, hourly: bool = False) -> str | None:
    """What is wrong with ``cron`` in words, or None. ``hourly``: an organisation's own schedule runs at most once an
    hour, so its minute is one number."""
    if len(cron) > MAX_CRON:
        return f"A schedule is at most {MAX_CRON} characters."
    fields = cron.split(" ")
    if len(fields) != len(FIELDS):
        return "A schedule has five fields: minute, hour, day of the month, month and day of the week."
    for value, (name, low, high) in zip(fields, FIELDS, strict=True):
        for part in value.split(","):
            found = PART.fullmatch(part)
            if found is None:
                return f"The {name} field is not a number, a range, a list or *."
            _, start, end, step = found.groups()
            numbers = [int(n) for n in (start, end) if n is not None]
            if any(n < low or n > high for n in numbers):
                return f"The {name} field takes {low} to {high}."
            if len(numbers) == 2 and numbers[0] > numbers[1]:
                return f"A range in the {name} field runs from low to high."
            if step is not None and int(step) == 0:
                return f"A step in the {name} field is at least 1."
    if hourly and not fields[0].isdigit():
        return "A schedule runs at most once an hour: give its minute as one number."
    return None


# ---------------------------------------------------------------- what an activation's schedule is


def kind_of(choice: Mapping[str, Any] | None) -> Kind:
    if choice is None:
        return "default"
    return "custom" if choice.get("cron") else "off"


@cache
def _zones() -> frozenset[str]:
    return frozenset(available_timezones())


def zone_of(profile: Mapping[str, Any] | None) -> str:
    """The organisation's time zone (its business profile's, ADR-0058), else UTC."""
    value = (profile or {}).get("timezone")
    return value if isinstance(value, str) and value in _zones() else UTC


def runs_with_defaults(manifest: Mapping[str, Any]) -> bool:
    """Whether a run with no parameters keeps to the manifest's ``params_schema``: scheduled runs give none."""
    try:
        return not params_errors(cast(ToolManifest, manifest), {})
    except (SchemaError, Unresolvable):
        return False


@dataclass(frozen=True)
class Plan:
    """One activation's schedule: what the organisation chose (``kind``), the cron that runs (None: no scheduled
    runs), in which time zone, paused or not, and why a chosen schedule cannot run (``blocked``)."""

    kind: Kind
    cron: str | None
    timezone: str
    paused: bool
    blocked: Blocked | None = None


def plan(
    choice: Mapping[str, Any] | None,
    status: str,
    manifest: Mapping[str, Any] | None,
    profile: Mapping[str, Any] | None,
    *,
    org_active: bool = True,
) -> Plan:
    """``manifest``: the release that runs (None: the pinned minor has none left)."""
    kind, zone, paused = kind_of(choice), zone_of(profile), status == "paused"
    if kind == "off" or manifest is None or not org_active:
        return Plan(kind, None, zone, paused)
    wanted = manifest.get("schedule_default") if kind == "default" else (choice or {}).get("cron")
    if not isinstance(wanted, str):
        return Plan(kind, None, zone, paused)  # a tool with no default schedule runs when someone starts it
    if cron_problem(wanted) is not None:
        return Plan(kind, None, zone, paused, "invalid_cron")
    if not runs_with_defaults(manifest):
        return Plan(kind, None, zone, paused, "needs_params")
    return Plan(kind, wanted, zone, paused)


# ---------------------------------------------------------------- keeping Temporal in step


def sync_id(tenant_id: str | None) -> str:
    return workflow_id("tool-schedules", tenant_id, SCHEDULES_KEY) if tenant_id else SCHEDULES_ALL_ID


def run_workflow_id(tenant_id: str, tool_id: str) -> str:
    """The workflow each firing starts (Temporal adds the firing's time)."""
    return workflow_id("tool-schedule", tenant_id, tool_id)


def temporal_schedule(org_id: str, tenant_id: str, tool_id: str, wanted: Plan) -> Any:
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )

    return Schedule(
        action=ScheduleActionStartWorkflow(
            SCHEDULED_RUN_WORKFLOW,
            ScheduledRunInput(org_id, tenant_id, tool_id),
            id=run_workflow_id(tenant_id, tool_id),
            task_queue=TOOLS_TASK_QUEUE,
        ),
        spec=ScheduleSpec(cron_expressions=[cast(str, wanted.cron)], time_zone_name=wanted.timezone),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=CATCHUP),
        state=ScheduleState(paused=wanted.paused, note="paused with the tool" if wanted.paused else None),
    )


async def keep(
    client: Any, schedule_id: str, schedule: Any | None, paused: bool, *, owner: str = "tool"
) -> str:
    """Makes the Temporal Schedule ``schedule_id`` hold ``schedule`` (None: no schedule), paused or not: ``created``,
    ``updated``, ``deleted`` or ``absent``. Idempotent: a retried activity changes nothing more. ``owner``: what the
    schedule is paused with, for the notes. Source schedules (ADR-0125) are kept the same way."""
    from temporalio.client import ScheduleAlreadyRunningError, ScheduleUpdate
    from temporalio.service import RPCError, RPCStatusCode

    handle = client.get_schedule_handle(schedule_id)
    if schedule is None:
        try:
            await handle.delete()
        except RPCError as exc:
            if exc.status != RPCStatusCode.NOT_FOUND:
                raise
            return "absent"
        return "deleted"
    try:
        await client.create_schedule(schedule_id, schedule)
        return "created"
    except ScheduleAlreadyRunningError:
        pass
    await handle.update(lambda _: ScheduleUpdate(schedule=schedule))
    # the state is said again: whatever the update kept, the schedule is paused exactly while its owner is
    if paused:
        await handle.pause(note=f"paused with the {owner}")
    else:
        await handle.unpause(note=f"resumed with the {owner}")
    return "updated"


async def apply(client: Any, org_id: str, tenant_id: str, tool_id: str, wanted: Plan) -> str:
    """Makes the activation's Temporal Schedule what ``wanted`` says (see ``keep``)."""
    schedule = None if wanted.cron is None else temporal_schedule(org_id, tenant_id, tool_id, wanted)
    return await keep(client, tool_schedule_id(tenant_id, tool_id), schedule, wanted.paused)


async def plans_of(session: AsyncSession, org: Org) -> list[tuple[str, Plan]]:
    """Every activation of ``org`` with what its schedule should be."""
    # imported here: activation imports this module for the routes' answers
    from control_api.activation import pinned_release

    rows = (
        await session.scalars(
            select(ToolActivation).where(ToolActivation.org_id == org.id).order_by(ToolActivation.tool_id)
        )
    ).all()
    found: list[tuple[str, Plan]] = []
    for a in rows:
        release: ToolVersion | None = await pinned_release(session, a.tool_id, a.pinned_version)
        found.append(
            (
                a.tool_id,
                plan(
                    a.schedule,
                    a.status,
                    release.manifest if release is not None else None,
                    org.business_profile,
                    org_active=org.status == "active",
                ),
            )
        )
    return found


@dataclass
class ScheduleActivities:
    settings: ControlSettings
    db: Database
    client: Callable[[], Any] | None = (
        None  # tests: a stand-in for Temporal's schedules; else this worker's client
    )

    def all(self) -> list[Any]:
        return [self.sync]

    def _client(self) -> Any:
        return self.client() if self.client is not None else activity.client()

    async def _orgs(self, inp: ToolSchedulesInput) -> list[tuple[uuid.UUID, str]]:
        if inp.tenant_id:
            return [(uuid.UUID(inp.org_id), inp.tenant_id)]
        async with self.db.platform_tx() as s:
            rows = await s.execute(
                select(Org.id, Org.tenant_id)
                .where(Org.id.in_(select(ToolActivation.org_id).distinct()))
                .order_by(Org.id)
            )
            return [(org_id, tenant_id) for org_id, tenant_id in rows.tuples() if tenant_id]

    @activity.defn(name=SYNC_SCHEDULES_ACTIVITY)
    async def sync(self, inp: ToolSchedulesInput) -> int:
        """Makes one organisation's schedules match its toolkit, or every organisation's; how many it checked."""
        client, checked = self._client(), 0
        for n, (org_id, tenant_id) in enumerate(await self._orgs(inp)):
            context.tenant_id_var.set(tenant_id)
            async with self.db.org_tx(org_id, None) as s:
                org = await s.get(Org, org_id)
                if org is None or org.tenant_id != tenant_id:
                    raise ApplicationError(
                        "the organisation and the tenant do not match", type=REFUSED, non_retryable=True
                    )
                wanted = await plans_of(s, org)
            done = [await apply(client, str(org_id), tenant_id, tool, p) for tool, p in wanted]
            checked += len(done)
            log.info(
                "tool schedules synced",
                extra={"tools": len(done), "scheduled": sum(1 for _, p in wanted if p.cron)},
            )
            activity.heartbeat(n)
        return checked


# ---------------------------------------------------------------- asking for a sync


async def request(workflows: Any, org: tuple[uuid.UUID, str] | None = None) -> str:
    """Ask for one organisation's schedules to be synced (``org``: its ID and tenant), or everyone's
    (signal-with-start): it runs now, or once more after the one running."""
    inp = ToolSchedulesInput(str(org[0]), org[1]) if org is not None else ToolSchedulesInput()
    wf_id = sync_id(org[1] if org is not None else None)
    await workflows.signal_with_start(
        TOOL_SCHEDULES_WORKFLOW,
        inp,
        workflow_id=wf_id,
        signal=SYNC_SCHEDULES_SIGNAL,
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
        log.warning("tool schedules not synced", extra={"error": type(exc).__name__})
        return False
    return True
