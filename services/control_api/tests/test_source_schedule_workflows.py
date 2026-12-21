"""The source schedules' workflows (P4-T6a, ADR-0125) on Temporal's time-skipping test server, with stand-in
activities and a stand-in sync on queue ``acquire``: a firing that may not sync starts nothing; one that may starts
the sync as a child under the source's one sync ID and waits for it; a sync already running ends the firing's run
``cancelled``; ``SourceSchedulesWorkflow`` runs again when asked meanwhile; the freshness sweep runs its activity."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from control_api.workflows.definitions import WORKFLOWS
from control_api.workflows.inputs import (
    END_SCHEDULED_SYNC_ACTIVITY,
    FRESHNESS_ACTIVITY,
    FRESHNESS_WORKFLOW,
    SCHEDULED_SYNC_ACTIVITY,
    SCHEDULED_SYNC_WORKFLOW,
    SOURCE_SCHEDULES_SIGNAL,
    SOURCE_SCHEDULES_WORKFLOW,
    SYNC_SOURCE_SCHEDULES_ACTIVITY,
    EndScheduledSyncInput,
    FreshnessResult,
    ScheduledSync,
    ScheduledSyncInput,
    SourceSchedulesInput,
)
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    SYNC_SOURCE_WORKFLOW,
    SyncSourceInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

SYNCED: list[SyncSourceInput] = []


@workflow.defn(name=SYNC_SOURCE_WORKFLOW)
class StubSync:
    """The acquire worker's side: records what it was asked to sync; a run ID ``fail`` fails, ``hold`` waits for a
    signal (a sync someone started that is still running)."""

    def __init__(self) -> None:
        self.released = False

    @workflow.signal
    def release(self) -> None:
        self.released = True

    @workflow.run
    async def run(self, inp: SyncSourceInput) -> dict[str, Any]:
        SYNCED.append(inp)
        if inp.sync_run_id == "fail":
            raise ApplicationError("the vendor refused", non_retryable=True)
        if inp.sync_run_id == "hold":
            await workflow.wait_condition(lambda: self.released)
        return {"status": "succeeded"}


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


def tenant() -> str:
    return f"t_{uuid.uuid4().hex[:10]}"


async def fire(
    env: WorkflowEnvironment, found: ScheduledSync, inp: ScheduledSyncInput, *, busy: bool = False
) -> tuple[str, list[Any]]:
    """Runs one firing with ``sources.scheduled_sync`` answering ``found``: its result and the end activity's
    calls. ``busy``: someone's sync of the source is running when it fires (released afterwards)."""
    queue = f"q-{uuid.uuid4().hex[:8]}"
    ended: list[EndScheduledSyncInput] = []

    @activity.defn(name=SCHEDULED_SYNC_ACTIVITY)
    async def scheduled_sync(_: ScheduledSyncInput) -> ScheduledSync:
        return found

    @activity.defn(name=END_SCHEDULED_SYNC_ACTIVITY)
    async def end(i: EndScheduledSyncInput) -> bool:
        ended.append(i)
        return True

    async with (
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[scheduled_sync, end]),
        Worker(
            env.client,
            task_queue=ACQUIRE_TASK_QUEUE,
            workflows=[StubSync],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        if not busy:
            result: str = await env.client.execute_workflow(
                SCHEDULED_SYNC_WORKFLOW, inp, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=str
            )
            return result, list(ended)
        # a sync waiting on nothing but a signal: the test server would skip time to its timeout while it waits
        with env.auto_time_skipping_disabled():
            running = await env.client.start_workflow(
                SYNC_SOURCE_WORKFLOW,
                SyncSourceInput(inp.org_id, inp.tenant_id, inp.source_id, "hold"),
                id=sync_workflow_id(inp.tenant_id, inp.source_id),
                task_queue=ACQUIRE_TASK_QUEUE,
            )
            result = await env.client.execute_workflow(
                SCHEDULED_SYNC_WORKFLOW, inp, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=str
            )
            await running.signal(StubSync.release)
            assert await running.result() == {"status": "succeeded"}
    return result, list(ended)


async def test_a_firing_that_may_not_sync_starts_nothing(env: WorkflowEnvironment) -> None:
    SYNCED.clear()
    inp = ScheduledSyncInput("o", tenant(), "s")
    assert await fire(env, ScheduledSync(reason="source_paused"), inp) == ("source_paused", [])
    assert SYNCED == []


async def test_a_firing_syncs_under_the_sources_one_sync_id_and_waits(env: WorkflowEnvironment) -> None:
    SYNCED.clear()
    t = tenant()
    inp = ScheduledSyncInput("o", t, "s")
    assert await fire(env, ScheduledSync(sync_run_id="r1"), inp) == ("synced", [])
    assert [SyncSourceInput("o", t, "s", "r1")] == SYNCED
    child = await env.client.get_workflow_handle(sync_workflow_id(t, "s")).describe()
    assert child.workflow_type == SYNC_SOURCE_WORKFLOW and child.task_queue == ACQUIRE_TASK_QUEUE


async def test_a_sync_that_fails_ends_the_firing_as_failed(env: WorkflowEnvironment) -> None:
    inp = ScheduledSyncInput("o", tenant(), "s")
    assert await fire(env, ScheduledSync(sync_run_id="fail"), inp) == ("failed", [])


async def test_a_sync_already_running_cancels_the_firings_run(env: WorkflowEnvironment) -> None:
    t = tenant()
    inp = ScheduledSyncInput("o", t, "s")
    result, ended = await fire(env, ScheduledSync(sync_run_id="r2"), inp, busy=True)
    assert (result, ended) == ("sync_running", [EndScheduledSyncInput("o", t, "r2", "sync_running")])


async def test_source_schedules_run_again_when_asked_meanwhile(env: WorkflowEnvironment) -> None:
    queue = f"q-{uuid.uuid4().hex[:8]}"
    wf_id = f"wf:source-schedules:{tenant()}:sources"
    seen: list[SourceSchedulesInput] = []

    @activity.defn(name=SYNC_SOURCE_SCHEDULES_ACTIVITY)
    async def sync(inp: SourceSchedulesInput) -> int:
        seen.append(inp)
        if len(seen) == 1:  # two requests while the first round runs: one more round
            for _ in range(2):
                await env.client.get_workflow_handle(wf_id).signal(SOURCE_SCHEDULES_SIGNAL, "schedule")
        return 4

    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[sync]):
        handle = await env.client.start_workflow(
            SOURCE_SCHEDULES_WORKFLOW,
            SourceSchedulesInput("o", "t"),
            id=wf_id,
            task_queue=queue,
            start_signal=SOURCE_SCHEDULES_SIGNAL,
            start_signal_args=["schedule"],
            result_type=int,
        )
        assert await handle.result() == 4
    assert seen == [SourceSchedulesInput("o", "t")] * 2


async def test_the_freshness_sweep_runs_its_activity(env: WorkflowEnvironment) -> None:
    queue = f"q-{uuid.uuid4().hex[:8]}"
    swept = asyncio.Event()

    @activity.defn(name=FRESHNESS_ACTIVITY)
    async def freshness() -> FreshnessResult:
        swept.set()
        return FreshnessResult(3, 1, 0)

    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[freshness]):
        result = await env.client.execute_workflow(
            FRESHNESS_WORKFLOW, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=FreshnessResult
        )
    assert swept.is_set() and result == FreshnessResult(3, 1, 0)
