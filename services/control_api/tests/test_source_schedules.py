"""API sources' schedules and freshness (P4-T6a, ADR-0125), without a database: what a source's schedule is, the
interval Temporal holds (never below the panel's shortest, offset per source), freshness, the patch's shape, and
asking for a sync."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from temporalio.client import ScheduleOverlapPolicy

from control_api import source_schedules as ss
from control_api.schemas import SourcePatch
from control_api.testing import FakeSchedules, InlineWorkflows
from control_api.workflows.inputs import (
    SCHEDULED_SYNC_WORKFLOW,
    SOURCE_SCHEDULES_ALL_ID,
    SOURCE_SCHEDULES_WORKFLOW,
    ScheduledSyncInput,
    SourceSchedulesInput,
)
from dcs_contracts.workflows import CONTROL_TASK_QUEUE

ORG = "0190b3c2-0000-7000-8000-000000000001"
TENANT = "t_abcdefghij"
SOURCE = "0190b3c2-0000-7000-8000-0000000000aa"
HOURLY = ss.Policy(default_minutes=60, min_minutes=60, factor=2)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def test_what_a_sources_schedule_is() -> None:
    assert ss.kind_of(None) == "default"
    assert ss.kind_of({"every_minutes": 180}) == "custom"
    assert ss.kind_of({"every_minutes": None}) == "off"
    assert ss.stored("default", None) is None
    assert ss.stored("custom", 180) == {"every_minutes": 180}
    assert ss.stored("off", None) == {"every_minutes": None}
    for kind, every in (("default", None), ("custom", 180), ("off", None)):
        assert ss.kind_of(ss.stored(kind, every)) == kind  # type: ignore[arg-type]


def test_no_interval_runs_below_the_panels_shortest() -> None:
    assert ss.interval_of(None, HOURLY) == 60
    assert ss.interval_of({"every_minutes": 240}, HOURLY) == 240
    assert ss.interval_of({"every_minutes": None}, HOURLY) is None
    # a stored interval the panel's floor has since risen above, and a default below it, run at the floor
    assert ss.interval_of({"every_minutes": 30}, HOURLY) == 60
    assert ss.interval_of(None, ss.Policy(default_minutes=30, min_minutes=45)) == 45


def test_each_source_syncs_at_its_own_minute_within_the_interval() -> None:
    offsets = {ss.offset_of(str(uuid.uuid4()), 60) for _ in range(50)}
    assert all(0 <= o < 3600 for o in offsets)
    assert len(offsets) > 40  # spread, not one minute for everyone
    assert ss.offset_of(SOURCE, 60) == ss.offset_of(SOURCE, 60)  # the same every time
    assert 0 <= ss.offset_of(SOURCE, 15) < 900


def test_what_temporal_holds_for_a_source() -> None:
    p = ss.plan(SOURCE, "api", "active", None, HOURLY)
    assert p == ss.Plan("default", 60, ss.offset_of(SOURCE, 60), False)
    assert ss.plan(SOURCE, "api", "paused", {"every_minutes": 120}, HOURLY).paused is True
    # needs_reauth and error keep their schedule: a firing finds the source cannot sync and makes no run
    assert ss.plan(SOURCE, "api", "needs_reauth", None, HOURLY).every_minutes == 60
    for none in (
        ss.plan(SOURCE, "api", "active", {"every_minutes": None}, HOURLY),
        ss.plan(SOURCE, "api", "deleted", None, HOURLY),
        ss.plan(SOURCE, "upload", "active", None, HOURLY),
        ss.plan(SOURCE, "api", "active", None, HOURLY, org_active=False),
    ):
        assert none.every_minutes is None


def test_freshness_follows_the_last_sync_that_landed_data() -> None:
    hour_ago = NOW - timedelta(hours=1)
    assert ss.freshness("active", 60, hour_ago, 2, NOW) == ss.Freshness("fresh", 120)
    three_hours = NOW - timedelta(hours=3)
    assert ss.freshness("active", 60, three_hours, 2, NOW) == ss.Freshness(
        "stale", 120, three_hours + timedelta(hours=2)
    )
    assert ss.freshness("needs_reauth", 60, three_hours, 2, NOW).state == "stale"
    assert ss.freshness("active", 60, None, 2, NOW) == ss.Freshness("unknown", 120)
    assert ss.freshness("paused", 60, three_hours, 2, NOW) == ss.Freshness("off")
    assert ss.freshness("active", None, three_hours, 2, NOW) == ss.Freshness("off")
    # exactly at the SLO is still fresh
    assert ss.freshness("active", 60, NOW - timedelta(hours=2), 2, NOW).state == "fresh"


def test_s01_and_s08_read_the_schedule_and_freshness() -> None:
    from control_api.models import Source

    source = Source(
        id=uuid.UUID(SOURCE),
        channel="api",
        status="active",
        schedule={"every_minutes": 180},
        last_sync_at=NOW - timedelta(hours=7),
    )
    schedule, fresh = ss.view(source, HOURLY, NOW)
    assert schedule.model_dump() == {
        "kind": "custom",
        "every_minutes": 180,
        "default_minutes": 60,
        "min_minutes": 60,
        "paused": False,
    }
    assert fresh.model_dump() == {
        "state": "stale",
        "slo_minutes": 360,
        "last_sync_at": NOW - timedelta(hours=7),
        "stale_since": NOW - timedelta(hours=1),
    }


def test_the_patch_takes_a_schedule() -> None:
    assert SourcePatch.model_validate({"schedule": {"kind": "default"}}).configures
    assert (
        SourcePatch.model_validate({"schedule": {"kind": "custom", "every_minutes": 120}}).schedule
        is not None
    )
    assert SourcePatch.model_validate({"schedule": {"kind": "off"}}).schedule is not None
    for bad in (
        {"kind": "custom"},
        {"kind": "default", "every_minutes": 60},
        {"kind": "off", "every_minutes": 60},
        {"kind": "custom", "every_minutes": 0},
        {"kind": "custom", "every_minutes": 20_000},
        {"kind": "weekly"},
        {"kind": "custom", "every_minutes": 60, "cron": "0 * * * *"},
    ):
        with pytest.raises(ValidationError):
            SourcePatch.model_validate({"schedule": bad})


async def test_temporal_is_made_to_hold_what_the_plan_says() -> None:
    fake = FakeSchedules()
    sid = f"sync:{TENANT}:{SOURCE}"
    wanted = ss.plan(SOURCE, "api", "active", None, HOURLY)
    assert await ss.apply(fake, ORG, TENANT, SOURCE, wanted) == "created"
    held = fake.schedules[sid]
    action = held.action
    assert (action.workflow, action.args, action.id, action.task_queue) == (  # type: ignore[attr-defined]
        SCHEDULED_SYNC_WORKFLOW,
        [ScheduledSyncInput(ORG, TENANT, SOURCE)],
        f"wf:sync-schedule:{TENANT}:{SOURCE}",
        CONTROL_TASK_QUEUE,
    )
    (interval,) = held.spec.intervals
    assert (interval.every, interval.offset) == (
        timedelta(hours=1),
        timedelta(seconds=ss.offset_of(SOURCE, 60)),
    )
    assert held.spec.cron_expressions == []
    assert (held.policy.overlap, held.policy.catchup_window) == (
        ScheduleOverlapPolicy.SKIP,
        timedelta(minutes=10),
    )
    assert held.state.paused is False

    paused = replace(wanted, every_minutes=240, paused=True)
    assert await ss.apply(fake, ORG, TENANT, SOURCE, paused) == "updated"
    assert fake.schedules[sid].spec.intervals[0].every == timedelta(hours=4)
    assert fake.schedules[sid].state.paused is True and fake.calls[-1] == ("pause", sid)
    assert fake.schedules[sid].state.note == "paused with the source"
    assert await ss.apply(fake, ORG, TENANT, SOURCE, wanted) == "updated"
    assert fake.schedules[sid].state.paused is False and fake.calls[-1] == ("unpause", sid)

    off = ss.plan(SOURCE, "api", "active", {"every_minutes": None}, HOURLY)
    assert await ss.apply(fake, ORG, TENANT, SOURCE, off) == "deleted"
    assert await ss.apply(fake, ORG, TENANT, SOURCE, off) == "absent"
    assert sid not in fake.schedules


async def test_a_sync_is_asked_for_one_organisation_or_everyone() -> None:
    flows = InlineWorkflows()
    org = (uuid.UUID(ORG), TENANT)
    assert await ss.request(flows, org) == f"wf:source-schedules:{TENANT}:sources"
    assert await ss.ask(flows) is True
    assert flows.signalled == [
        (
            SOURCE_SCHEDULES_WORKFLOW,
            SourceSchedulesInput(ORG, TENANT),
            f"wf:source-schedules:{TENANT}:sources",
            "schedule",
        ),
        (SOURCE_SCHEDULES_WORKFLOW, SourceSchedulesInput(), SOURCE_SCHEDULES_ALL_ID, "schedule"),
    ]

    class Unreachable:
        async def signal_with_start(self, *args: Any, **kwargs: Any) -> str:
            assert kwargs["task_queue"] == CONTROL_TASK_QUEUE
            raise RuntimeError("temporal is down")

    assert await ss.ask(Unreachable(), org) is False  # logged; the committed change stands


async def test_the_panels_values_are_read_from_the_registry() -> None:
    class Config:
        async def get_int(self, key: str) -> int:
            return {ss.DEFAULT_KEY: 90, ss.MIN_KEY: 30, ss.FACTOR_KEY: 3, ss.DB_DEFAULT_KEY: 720}[key]

    assert await ss.policy_of(Config()) == ss.Policy(90, 30, 3, 720)
    assert {ss.DEFAULT_KEY, ss.DB_DEFAULT_KEY, ss.MIN_KEY} == ss.SETTINGS  # the factor changes no schedule


class Client:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []
        self.created: list[tuple[str, Any]] = []
        self.error = error

    async def start_workflow(self, workflow: str, arg: Any, **kwargs: Any) -> Any:
        self.calls.append((workflow, arg, kwargs))
        return type("Handle", (), {"id": kwargs["id"]})()

    async def create_schedule(self, schedule_id: str, schedule: Any) -> None:
        if self.error is not None:
            raise self.error
        self.created.append((schedule_id, schedule))


async def test_the_control_worker_asks_for_every_sources_schedule_when_it_starts() -> None:
    from control_api.worker import ensure_source_schedules

    client = Client()
    await ensure_source_schedules(client)  # type: ignore[arg-type]
    assert [(w, a, k["id"], k["start_signal"]) for w, a, k in client.calls] == [
        (SOURCE_SCHEDULES_WORKFLOW, SourceSchedulesInput(), SOURCE_SCHEDULES_ALL_ID, "sync")
    ]


async def test_the_freshness_sweep_is_scheduled_once_every_quarter_hour() -> None:
    from temporalio.client import ScheduleAlreadyRunningError

    from control_api.settings import get_settings
    from control_api.worker import FRESHNESS_EVERY, ensure_freshness_schedule
    from control_api.workflows.inputs import FRESHNESS_SCHEDULE_ID, FRESHNESS_WORKFLOW, FRESHNESS_WORKFLOW_ID

    client = Client()
    await ensure_freshness_schedule(client, get_settings())  # type: ignore[arg-type]
    ((sid, schedule),) = client.created
    assert sid == FRESHNESS_SCHEDULE_ID and timedelta(minutes=15) == FRESHNESS_EVERY
    assert (schedule.action.workflow, schedule.action.id) == (FRESHNESS_WORKFLOW, FRESHNESS_WORKFLOW_ID)
    assert schedule.spec.intervals[0].every == FRESHNESS_EVERY
    assert schedule.policy.overlap == ScheduleOverlapPolicy.SKIP
    # every start after the first finds it there
    await ensure_freshness_schedule(Client(ScheduleAlreadyRunningError()), get_settings())  # type: ignore[arg-type]
