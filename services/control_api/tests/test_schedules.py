"""Scheduled tool runs (P3-T7d1, ADR-0103) without a database: the cron rules, what an activation's schedule is, the
PATCH body's checks, making a stand-in for Temporal's schedules match a plan, and asking for a sync."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from temporalio.client import ScheduleOverlapPolicy
from temporalio.service import RPCError, RPCStatusCode

from control_api import schedules
from control_api.activation import ActivationChange
from control_api.testing import FakeHandle, FakeSchedules, InlineWorkflows
from dcs_contracts.workflows import (
    CONTROL_TASK_QUEUE,
    SCHEDULED_RUN_WORKFLOW,
    SCHEDULES_ALL_ID,
    TOOL_SCHEDULES_WORKFLOW,
    TOOLS_TASK_QUEUE,
    ScheduledRunInput,
    ToolSchedulesInput,
)

TENANT = "t_0123456789abcdef"
ORG = "0190aa00-0000-7000-8000-000000000001"
MANIFEST: dict[str, Any] = {"schedule_default": "0 6 * * *", "params_schema": {"type": "object"}}
KOLKATA = {"timezone": "Asia/Kolkata"}


@pytest.mark.parametrize(
    "cron", ["0 6 * * *", "30 6 * * 1", "0 */6 * * 1-5", "15 8,12 1 * *", "0 0 1-15/2 1,7 0", "*/5 * * * *"]
)
def test_five_numeric_fields_in_range_make_a_schedule(cron: str) -> None:
    assert schedules.cron_problem(cron) is None


@pytest.mark.parametrize(
    ("cron", "words"),
    [
        ("0 6 * *", "five fields"),
        ("0  6 * * *", "five fields"),
        ("60 * * * *", "minute field takes 0 to 59"),
        ("0 24 * * *", "hour field takes 0 to 23"),
        ("0 6 0 * *", "day of the month field takes 1 to 31"),
        ("0 6 * 13 *", "month field takes 1 to 12"),
        ("0 6 * * 7", "day of the week field takes 0 to 6"),
        ("5-1 * * * *", "from low to high"),
        ("0/0 * * * *", "at least 1"),
        ("a * * * *", "not a number"),
        ("0 6 * * MON", "not a number"),
        ("0 6 L * *", "not a number"),
        ("0 " + "1," * 40 + "2 * * *", "at most 64 characters"),
    ],
)
def test_a_cron_out_of_its_rules_is_said_in_words(cron: str, words: str) -> None:
    assert words in (schedules.cron_problem(cron) or "")


def test_an_organisations_own_schedule_runs_at_most_once_an_hour() -> None:
    assert schedules.cron_problem("0 * * * *", hourly=True) is None
    assert schedules.cron_problem("45 9 * * 1-5", hourly=True) is None
    for cron in ("*/5 * * * *", "0,30 * * * *", "0-10 6 * * *", "* 6 * * *"):
        assert "at most once an hour" in (schedules.cron_problem(cron, hourly=True) or ""), cron


def test_what_an_activations_schedule_is() -> None:
    plan = schedules.plan
    assert plan(None, "active", MANIFEST, KOLKATA) == schedules.Plan(
        "default", "0 6 * * *", "Asia/Kolkata", False
    )
    assert plan(None, "paused", MANIFEST, None) == schedules.Plan("default", "0 6 * * *", "UTC", True)
    custom = plan({"cron": "30 7 * * 1-5"}, "active", MANIFEST, KOLKATA)
    assert (custom.kind, custom.cron) == ("custom", "30 7 * * 1-5")
    assert plan({"cron": None}, "active", MANIFEST, KOLKATA) == schedules.Plan(
        "off", None, "Asia/Kolkata", False
    )
    assert plan(None, "active", None, KOLKATA).cron is None  # no release left in the pinned minor
    assert plan(None, "active", MANIFEST, KOLKATA, org_active=False).cron is None
    manual = plan(None, "active", MANIFEST | {"schedule_default": None}, KOLKATA)
    assert (manual.cron, manual.blocked) == (None, None)  # a tool with no default runs when started
    assert plan(None, "active", MANIFEST, {"timezone": "Mars/Olympus"}).timezone == "UTC"
    assert plan(None, "active", MANIFEST, {"timezone": 5}).timezone == "UTC"


def test_a_chosen_schedule_that_cannot_run_says_why() -> None:
    needs = MANIFEST | {"params_schema": {"type": "object", "required": ["months"]}}
    assert schedules.plan(None, "active", needs, None) == schedules.Plan(
        "default", None, "UTC", False, "needs_params"
    )
    broken = MANIFEST | {"params_schema": {"$ref": "#/nowhere"}}
    assert schedules.plan({"cron": "0 6 * * *"}, "active", broken, None).blocked == "needs_params"
    odd = MANIFEST | {"schedule_default": "99 * * * *"}  # the manifest's pattern lets it through
    assert schedules.plan(None, "active", odd, None).blocked == "invalid_cron"
    assert schedules.plan({"cron": None}, "active", needs, None).blocked is None  # off: nothing to block


def test_the_patch_takes_a_status_a_schedule_or_both() -> None:
    assert ActivationChange.model_validate({"status": "paused"}).schedule is None
    custom = ActivationChange.model_validate({"schedule": {"kind": "custom", "cron": "30 7 * * 1-5"}})
    assert custom.schedule is not None and custom.schedule.stored() == {"cron": "30 7 * * 1-5"}
    off = ActivationChange.model_validate({"status": "active", "schedule": {"kind": "off"}})
    assert off.schedule is not None and off.schedule.stored() == {"cron": None}
    default = ActivationChange.model_validate({"schedule": {"kind": "default"}})
    assert default.schedule is not None and default.schedule.stored() is None
    for body, words in (
        ({}, "give a status, a schedule or both"),
        ({"schedule": {"kind": "custom"}}, "needs a cron"),
        ({"schedule": {"kind": "custom", "cron": "*/5 * * * *"}}, "at most once an hour"),
        ({"schedule": {"kind": "custom", "cron": "0 6 * *"}}, "five fields"),
        ({"schedule": {"kind": "default", "cron": "0 6 * * *"}}, "only a custom schedule"),
        ({"schedule": {"kind": "off", "cron": "0 6 * * *"}}, "only a custom schedule"),
        ({"schedule": {"kind": "weekly"}}, "kind"),
        ({"schedule": {"kind": "custom", "cron": "0 6 * * *", "zone": "UTC"}}, "zone"),
    ):
        with pytest.raises(ValidationError, match=words):
            ActivationChange.model_validate(body)


async def test_temporal_is_made_to_hold_what_the_plan_says() -> None:
    fake = FakeSchedules()
    sid = f"tool-run:{TENANT}:ref.revenue_by_month"
    wanted = schedules.plan(None, "active", MANIFEST, KOLKATA)
    assert await schedules.apply(fake, ORG, TENANT, "ref.revenue_by_month", wanted) == "created"
    held = fake.schedules[sid]
    action = held.action
    assert (action.workflow, action.args, action.id, action.task_queue) == (  # type: ignore[attr-defined]
        SCHEDULED_RUN_WORKFLOW,
        [ScheduledRunInput(ORG, TENANT, "ref.revenue_by_month")],
        f"wf:tool-schedule:{TENANT}:ref.revenue_by_month",
        TOOLS_TASK_QUEUE,
    )
    assert (held.spec.cron_expressions, held.spec.time_zone_name) == (["0 6 * * *"], "Asia/Kolkata")
    assert (held.policy.overlap, held.policy.catchup_window) == (
        ScheduleOverlapPolicy.SKIP,
        timedelta(minutes=10),
    )
    assert held.state.paused is False

    paused = replace(wanted, cron="30 7 * * 1-5", paused=True)
    assert await schedules.apply(fake, ORG, TENANT, "ref.revenue_by_month", paused) == "updated"
    assert fake.schedules[sid].spec.cron_expressions == ["30 7 * * 1-5"]
    assert fake.schedules[sid].state.paused is True and fake.calls[-1] == ("pause", sid)
    assert await schedules.apply(fake, ORG, TENANT, "ref.revenue_by_month", wanted) == "updated"
    assert fake.schedules[sid].state.paused is False and fake.calls[-1] == ("unpause", sid)

    off = schedules.plan({"cron": None}, "active", MANIFEST, KOLKATA)
    assert await schedules.apply(fake, ORG, TENANT, "ref.revenue_by_month", off) == "deleted"
    assert await schedules.apply(fake, ORG, TENANT, "ref.revenue_by_month", off) == "absent"
    assert sid not in fake.schedules


async def test_a_schedule_error_other_than_not_found_is_raised() -> None:
    class Down(FakeHandle):
        async def delete(self) -> None:
            raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")

    class DownSchedules(FakeSchedules):
        def get_schedule_handle(self, schedule_id: str) -> FakeHandle:
            return Down(self, schedule_id)

    off = schedules.Plan("off", None, "UTC", False)
    with pytest.raises(RPCError):
        await schedules.apply(DownSchedules(), ORG, TENANT, "ref.echo", off)


async def test_a_sync_is_asked_for_one_organisation_or_everyone() -> None:
    import uuid

    flows = InlineWorkflows()
    org = (uuid.UUID(ORG), TENANT)
    assert await schedules.request(flows, org) == f"wf:tool-schedules:{TENANT}:toolkit"
    assert await schedules.ask(flows) is True
    assert flows.signalled == [
        (
            TOOL_SCHEDULES_WORKFLOW,
            ToolSchedulesInput(ORG, TENANT),
            f"wf:tool-schedules:{TENANT}:toolkit",
            "schedule",
        ),
        (TOOL_SCHEDULES_WORKFLOW, ToolSchedulesInput(), SCHEDULES_ALL_ID, "schedule"),
    ]

    class Unreachable:
        async def signal_with_start(self, *args: Any, **kwargs: Any) -> str:
            assert kwargs["task_queue"] == CONTROL_TASK_QUEUE
            raise RuntimeError("temporal is down")

    assert await schedules.ask(Unreachable(), org) is False  # logged; the committed change stands


async def test_the_control_worker_asks_for_every_organisations_sync_when_it_starts() -> None:
    from control_api.worker import ensure_tool_schedules

    class Client:
        def __init__(self, error: Exception | None = None) -> None:
            self.calls: list[tuple[str, Any, dict[str, Any]]] = []
            self.error = error

        async def start_workflow(self, workflow: str, arg: Any, **kwargs: Any) -> Any:
            self.calls.append((workflow, arg, kwargs))
            if self.error is not None:
                raise self.error
            return type("Handle", (), {"id": kwargs["id"]})()

    client = Client()
    await ensure_tool_schedules(client)  # type: ignore[arg-type]
    assert client.calls == [
        (
            TOOL_SCHEDULES_WORKFLOW,
            ToolSchedulesInput(),
            {
                "id": SCHEDULES_ALL_ID,
                "task_queue": CONTROL_TASK_QUEUE,
                "start_signal": "sync",
                "start_signal_args": ["schedule"],
            },
        )
    ]
    await ensure_tool_schedules(Client(RuntimeError("temporal is down")))  # type: ignore[arg-type]  # logged
