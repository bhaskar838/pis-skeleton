"""Ingest workflows on a real Temporal test server (time-skipping) with stub activities: paths and recovery."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput
from parse_worker.contracts import (
    INGEST_SWEEP_WORKFLOW,
    FinishInput,
    IngestOutcome,
    LandingResult,
    RouteResult,
    StuckUpload,
    SweepReport,
    SweepResult,
)
from parse_worker.workflows.ingest import WORKFLOWS

pytestmark = pytest.mark.integration


def upload_input() -> IngestFileInput:
    return IngestFileInput(
        str(uuid.uuid4()), str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4())
    )


class Stubs:
    """Records every activity call; behaviour is set per test."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.finished: list[FinishInput] = []
        self.begin_status = "ingesting"
        self.landing = LandingResult("landed", "tenants/t/landing/s/u", "a" * 64, 3)
        self.route_result = RouteResult(None, "UNSUPPORTED_FORMAT")
        self.land_error: Exception | None = None
        self.stuck: list[StuckUpload] = []
        self.begin_gate: asyncio.Event | None = None

    def activities(self) -> list[Any]:
        @activity.defn(name="ingest.begin")
        async def begin(inp: IngestFileInput) -> str:
            self.calls.append("begin")
            if self.begin_gate is not None:
                await self.begin_gate.wait()
            return self.begin_status

        @activity.defn(name="ingest.land")
        async def land(inp: IngestFileInput) -> LandingResult:
            self.calls.append("land")
            if self.land_error is not None:
                raise self.land_error
            return self.landing

        @activity.defn(name="ingest.route")
        async def route(inp: IngestFileInput) -> RouteResult:
            self.calls.append("route")
            return self.route_result

        @activity.defn(name="ingest.finish")
        async def finish(fin: FinishInput) -> IngestOutcome:
            self.calls.append(f"finish:{fin.outcome}")
            self.finished.append(fin)
            return IngestOutcome(fin.outcome, fin.reason)

        @activity.defn(name="ingest.sweep_stale_uploads")
        async def sweep() -> SweepResult:
            self.calls.append("sweep")
            return SweepResult(tickets_expired=2, uploads_abandoned=1)

        @activity.defn(name="ingest.stuck_uploads")
        async def stuck() -> list[StuckUpload]:
            self.calls.append("stuck")
            return self.stuck

        return [begin, land, route, finish, sweep, stuck]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run_ingest(env: WorkflowEnvironment, stubs: Stubs, inp: IngestFileInput) -> IngestOutcome:
    async with Worker(
        env.client, task_queue=INGEST_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()
    ):
        result: IngestOutcome = await env.client.execute_workflow(
            INGEST_FILE_WORKFLOW,
            inp,
            id=f"wf:ingest:{inp.tenant_id}:{inp.upload_id}",
            task_queue=INGEST_TASK_QUEUE,
            result_type=IngestOutcome,
        )
    return result


async def test_landed_file_without_parser_is_quarantined(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    inp = upload_input()
    result = await run_ingest(env, stubs, inp)
    assert result == IngestOutcome("quarantined", "UNSUPPORTED_FORMAT")
    assert stubs.calls == ["begin", "land", "route", "finish:quarantined"]
    assert stubs.finished[0].upload == inp


async def test_duplicate_stops_after_landing(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    original = str(uuid.uuid4())
    stubs.landing = LandingResult("duplicate", "tenants/t/landing/s/o", "b" * 64, 3, duplicate_of=original)
    result = await run_ingest(env, stubs, upload_input())
    assert result.outcome == "duplicate"
    assert stubs.calls == ["begin", "land", "finish:duplicate"]
    assert stubs.finished[0].stats == {"duplicate_of": original}


async def test_landing_failure_is_finished_as_failed(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.landing = LandingResult("failed", error="size-mismatch")
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("failed", "size-mismatch")
    assert stubs.calls == ["begin", "land", "finish:failed"]


@pytest.mark.parametrize("status", ["ingested", "cancelled", "expired"])
async def test_nothing_happens_when_the_upload_is_not_ingestable(
    env: WorkflowEnvironment, status: str
) -> None:
    stubs = Stubs()
    stubs.begin_status = status
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("skipped", status)
    assert stubs.calls == ["begin"]


async def test_activity_failure_ends_the_run_as_failed(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.land_error = ApplicationError("bucket gone", non_retryable=True)
    with pytest.raises(WorkflowFailureError):
        await run_ingest(env, stubs, upload_input())
    assert stubs.calls == ["begin", "land", "finish:failed"]
    assert stubs.finished[0].reason == "INTERNAL_ERROR"


async def test_sweep_restarts_stuck_uploads(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stuck = upload_input()
    wf_id = f"wf:ingest:{stuck.tenant_id}:{stuck.upload_id}"
    stubs.stuck = [StuckUpload(stuck, wf_id)]
    async with Worker(
        env.client, task_queue=INGEST_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()
    ):
        report: SweepReport = await env.client.execute_workflow(
            INGEST_SWEEP_WORKFLOW,
            id=f"wf:ingest-sweep:test:{uuid.uuid4()}",
            task_queue=INGEST_TASK_QUEUE,
            result_type=SweepReport,
        )
        assert report == SweepReport(tickets_expired=2, uploads_abandoned=1, restarted=1)
        child = await env.client.get_workflow_handle(wf_id, result_type=IngestOutcome).result()
    assert child.outcome == "quarantined"
    assert stubs.calls[:2] == ["sweep", "stuck"] and stubs.calls[-1] == "finish:quarantined"


async def test_sweep_leaves_a_running_workflow_alone(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.begin_gate = asyncio.Event()
    busy = upload_input()
    wf_id = f"wf:ingest:{busy.tenant_id}:{busy.upload_id}"
    stubs.stuck = [StuckUpload(busy, wf_id)]
    async with Worker(
        env.client, task_queue=INGEST_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()
    ):
        handle = await env.client.start_workflow(
            INGEST_FILE_WORKFLOW, busy, id=wf_id, task_queue=INGEST_TASK_QUEUE, result_type=IngestOutcome
        )
        report: SweepReport = await env.client.execute_workflow(
            INGEST_SWEEP_WORKFLOW,
            id=f"wf:ingest-sweep:test:{uuid.uuid4()}",
            task_queue=INGEST_TASK_QUEUE,
            result_type=SweepReport,
        )
        assert report.restarted == 0
        stubs.begin_gate.set()
        assert (await handle.result()).outcome == "quarantined"
    assert stubs.calls.count("begin") == 1
