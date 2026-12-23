"""``WebhookWorkflow`` (P4-T6c, ADR-0127) on Temporal's time-skipping test server, with stand-in activities and a
stand-in sync on queue ``acquire``: hooks gathered in one window sync once, as a ``webhook`` firing with their inbox
keys, and are then dropped; a sync that fails or lands part of them tries them again, up to three times; a source that
cannot sync drops them at once; a sync already running makes them wait for the next window."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from control_api.workflows.definitions import WEBHOOK_TRIES, WORKFLOWS
from control_api.workflows.inputs import (
    END_SCHEDULED_SYNC_ACTIVITY,
    SCHEDULED_SYNC_ACTIVITY,
    EndScheduledSyncInput,
    ScheduledSync,
    ScheduledSyncInput,
)
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    DROP_INBOX_ACTIVITY,
    SYNC_SOURCE_WORKFLOW,
    WEBHOOK_SIGNAL,
    WEBHOOK_TRIGGER,
    WEBHOOK_WORKFLOW,
    DropInboxInput,
    SyncSourceInput,
    WebhookInput,
    webhook_workflow_id,
)

pytestmark = pytest.mark.integration

SYNCED: list[SyncSourceInput] = []


@workflow.defn(name=SYNC_SOURCE_WORKFLOW)
class StubSync:
    """The acquire worker's side: a run ID starting ``fail`` fails, one starting ``partial`` lands part."""

    @workflow.run
    async def run(self, inp: SyncSourceInput) -> dict[str, Any]:
        SYNCED.append(inp)
        if inp.sync_run_id.startswith("fail"):
            raise ApplicationError("the store failed", non_retryable=True)
        if inp.sync_run_id.startswith("partial"):
            return {"outcome": "partial", "reason": "store_failed"}
        return {"outcome": "succeeded"}


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def hooks(
    env: WorkflowEnvironment, answers: list[ScheduledSync], keys: list[str]
) -> tuple[int, list[ScheduledSyncInput], list[DropInboxInput]]:
    """Signals ``keys`` as control-api does, with ``sources.scheduled_sync`` answering ``answers`` in turn (the last
    one again once they run out): the workflow's result, what it asked and what it dropped."""
    SYNCED.clear()
    queue, tenant = f"q-{uuid.uuid4().hex[:8]}", f"t_{uuid.uuid4().hex[:10]}"
    asked: list[ScheduledSyncInput] = []
    dropped: list[DropInboxInput] = []

    @activity.defn(name=SCHEDULED_SYNC_ACTIVITY)
    async def scheduled_sync(inp: ScheduledSyncInput) -> ScheduledSync:
        asked.append(inp)
        return answers[min(len(asked), len(answers)) - 1]

    @activity.defn(name=END_SCHEDULED_SYNC_ACTIVITY)
    async def end(_: EndScheduledSyncInput) -> bool:
        return True

    @activity.defn(name=DROP_INBOX_ACTIVITY)
    async def drop(inp: DropInboxInput) -> int:
        dropped.append(inp)
        return len(inp.keys)

    async with (
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[scheduled_sync, end]),
        Worker(
            env.client,
            task_queue=ACQUIRE_TASK_QUEUE,
            workflows=[StubSync],
            activities=[drop],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = None
        for key in keys:
            handle = await env.client.start_workflow(
                WEBHOOK_WORKFLOW,
                WebhookInput("o", tenant, "s", batch_seconds=30),
                id=webhook_workflow_id(tenant, "s"),
                task_queue=queue,
                start_signal=WEBHOOK_SIGNAL,
                start_signal_args=[key],
                result_type=int,
            )
        assert handle is not None
        result: int = await handle.result()
    for inp in asked:
        assert (inp.org_id, inp.tenant_id, inp.source_id, inp.trigger) == ("o", tenant, "s", WEBHOOK_TRIGGER)
    for d in dropped:
        assert (d.tenant_id, d.source_id) == (tenant, "s")
    return result, asked, dropped


async def test_hooks_of_one_window_sync_once_then_are_dropped(env: WorkflowEnvironment) -> None:
    result, asked, dropped = await hooks(env, [ScheduledSync(sync_run_id="r1")], ["k3", "k1", "k2", "k1"])
    assert result == 3
    assert [a.inbox for a in asked] == [["k1", "k2", "k3"]]
    assert [(s.sync_run_id, s.inbox) for s in SYNCED] == [("r1", ["k1", "k2", "k3"])]
    assert [d.keys for d in dropped] == [["k1", "k2", "k3"]]


async def test_a_sync_that_fails_tries_its_hooks_again_then_drops_them(env: WorkflowEnvironment) -> None:
    result, asked, dropped = await hooks(env, [ScheduledSync(sync_run_id="fail-1")], ["k1"])
    assert result == 0
    assert len(asked) == len(SYNCED) == WEBHOOK_TRIES
    assert [d.keys for d in dropped] == [["k1"]]  # once, after the last try


async def test_a_sync_that_lands_part_tries_them_again(env: WorkflowEnvironment) -> None:
    answers = [ScheduledSync(sync_run_id="partial-1"), ScheduledSync(sync_run_id="r2")]
    result, asked, dropped = await hooks(env, answers, ["k1", "k2"])
    assert result == 2
    assert [a.inbox for a in asked] == [["k1", "k2"], ["k1", "k2"]]
    assert [d.keys for d in dropped] == [["k1", "k2"]]


async def test_hooks_a_source_cannot_sync_are_dropped_at_once(env: WorkflowEnvironment) -> None:
    result, asked, dropped = await hooks(env, [ScheduledSync(reason="source_paused")], ["k1"])
    assert (result, len(asked), SYNCED) == (0, 1, [])
    assert [d.keys for d in dropped] == [["k1"]]


@pytest.mark.parametrize("busy", ["sync_running", "org_busy"])  # the source's own sync, or the org's cap
async def test_hooks_wait_for_a_sync_already_running(env: WorkflowEnvironment, busy: str) -> None:
    answers = [ScheduledSync(reason=busy), ScheduledSync(sync_run_id="r3")]
    result, asked, dropped = await hooks(env, answers, ["k1"])
    assert result == 1
    assert [a.inbox for a in asked] == [["k1"], ["k1"]]
    assert [s.sync_run_id for s in SYNCED] == ["r3"]
    assert [d.keys for d in dropped] == [["k1"]]
