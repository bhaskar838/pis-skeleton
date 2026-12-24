"""A paired machine's sync (P5-T3d2, ADR-0160 §7) on the time-skipping server with stand-in activities: asked, waited
for however long, its files handed over before anything is remembered, and its pieces dropped whatever happened."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from acquire_worker.contracts import (
    BEGIN_ACTIVITY,
    BRIDGE_ASK_ACTIVITY,
    BRIDGE_COLLECT_ACTIVITY,
    BRIDGE_COMMIT_ACTIVITY,
    BRIDGE_DROP_ACTIVITY,
    BRIDGE_TASK_QUEUE,
    BRIDGE_WAIT_ACTIVITY,
    FINISH_ACTIVITY,
    SYNC_REFUSED,
    SYNC_TASK_QUEUE,
    BeginResult,
    BridgeAnswer,
    BridgeAsked,
    BridgeCollected,
    BridgeJobInput,
    CommitResult,
    FinishInput,
    SyncOutcome,
)
from acquire_worker.workflows import WORKFLOWS
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    CONTROL_TASK_QUEUE,
    DRIVE_FILES_ACTIVITY,
    INGEST_FILE_WORKFLOW,
    INGEST_TASK_QUEUE,
    DriveFile,
    DriveFilesInput,
    DriveFilesResult,
    IngestFileInput,
    SyncSourceInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

JOB = str(uuid.uuid4())
FILE = DriveFile(
    str(uuid.uuid4()), "ledgers.xml", "ledgers.xml", "ab" * 32, 10, "staging/x", "application/xml"
)


@workflow.defn(name=INGEST_FILE_WORKFLOW)
class StubIngest:
    @workflow.run
    async def run(self, inp: IngestFileInput) -> None:
        return None


class Stubs:
    def __init__(self, answer: BridgeAnswer) -> None:
        self.calls: list[str] = []
        self.asked = BridgeAsked(JOB, None, 36 * 60)
        self.answer = answer
        self.collected = BridgeCollected([FILE])
        self.finished: list[FinishInput] = []
        self.handed: list[DriveFilesInput] = []
        self.wait_fails = 0
        self.fails: str | None = None

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if self.fails == name:
            raise ApplicationError("no", type=SYNC_REFUSED, non_retryable=True)

    def activities(self) -> list[Any]:
        @activity.defn(name=BEGIN_ACTIVITY)
        async def begin(inp: SyncSourceInput) -> BeginResult:
            self._step("begin")
            return BeginResult(True, connector="tally", version="0.1.0", bridge=True)

        @activity.defn(name=BRIDGE_ASK_ACTIVITY)
        async def ask(inp: SyncSourceInput) -> BridgeAsked:
            self._step("ask")
            return self.asked

        @activity.defn(name=BRIDGE_COMMIT_ACTIVITY)
        async def commit(inp: BridgeJobInput) -> CommitResult:
            self._step("commit")
            return CommitResult(1)

        @activity.defn(name=BRIDGE_DROP_ACTIVITY)
        async def drop(inp: BridgeJobInput) -> int:
            self._step("drop")
            return 3

        @activity.defn(name=FINISH_ACTIVITY)
        async def finish(inp: FinishInput) -> SyncOutcome:
            self.calls.append(f"finish:{inp.outcome}")
            self.finished.append(inp)
            return SyncOutcome(inp.outcome, inp.reason, None)

        return [begin, ask, commit, drop, finish]

    def waiting(self) -> list[Any]:
        @activity.defn(name=BRIDGE_WAIT_ACTIVITY)
        async def wait(inp: BridgeJobInput) -> BridgeAnswer:
            assert inp.job_id == JOB
            if activity.info().attempt <= self.wait_fails:
                raise RuntimeError("the worker went away")  # as every deployment has it
            self._step("wait")
            return self.answer

        return [wait]

    def syncing(self) -> list[Any]:
        @activity.defn(name=BRIDGE_COLLECT_ACTIVITY)
        async def collect(inp: BridgeJobInput) -> BridgeCollected:
            self._step("collect")
            return self.collected

        return [collect]

    def control(self) -> list[Any]:
        @activity.defn(name=DRIVE_FILES_ACTIVITY)
        async def drive_files(inp: DriveFilesInput) -> DriveFilesResult:
            self._step("hand_over")
            self.handed.append(inp)
            return DriveFilesResult(
                [
                    IngestFileInput(f.upload_id, inp.org_id, inp.tenant_id, inp.source_id, "r")
                    for f in inp.files
                ]
            )

        return [drive_files]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run_sync(env: WorkflowEnvironment, stubs: Stubs) -> tuple[SyncSourceInput, SyncOutcome]:
    inp = SyncSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4()))
    async with (
        Worker(env.client, task_queue=ACQUIRE_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()),
        Worker(env.client, task_queue=BRIDGE_TASK_QUEUE, activities=stubs.waiting()),
        Worker(env.client, task_queue=SYNC_TASK_QUEUE, activities=stubs.syncing()),
        Worker(env.client, task_queue=CONTROL_TASK_QUEUE, activities=stubs.control()),
        Worker(
            env.client,
            task_queue=INGEST_TASK_QUEUE,
            workflows=[StubIngest],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result: SyncOutcome = await env.client.execute_workflow(
            "SyncSourceWorkflow",
            inp,
            id=sync_workflow_id(inp.tenant_id, inp.source_id),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=SyncOutcome,
        )
        for file in stubs.handed[-1].files if stubs.handed else []:
            ingest = env.client.get_workflow_handle(f"wf:ingest:{inp.tenant_id}:{file.upload_id}")
            await asyncio.wait_for(ingest.result(), 30)
    return inp, result


async def test_an_answer_is_handed_over_before_anything_is_remembered(env: WorkflowEnvironment) -> None:
    stubs = Stubs(BridgeAnswer("partial", "unreachable", 4, 4000))
    stubs.wait_fails = 12  # more restarts than any other activity's retries
    inp, outcome = await run_sync(env, stubs)
    assert outcome == SyncOutcome("partial", "unreachable", None)
    assert stubs.calls == [
        *("begin", "ask", "wait", "collect", "hand_over", "commit"),
        *("finish:partial", "drop"),
    ]
    assert stubs.handed == [
        DriveFilesInput(inp.org_id, inp.tenant_id, inp.source_id, inp.sync_run_id, [FILE], "bridge")
    ]
    stats = stubs.finished[0].stats
    assert stats["bridge"] == {"job_id": JOB, "pieces": 4, "bytes": 4000}
    assert (stats["connector"], stats["files"], stats["records"]) == ("tally/0.1.0", 1, 1)


async def test_an_unchanged_machine_brings_nothing_and_is_remembered(env: WorkflowEnvironment) -> None:
    stubs = Stubs(BridgeAnswer("unchanged"))
    _, outcome = await run_sync(env, stubs)
    assert outcome == SyncOutcome("succeeded", None, None)
    assert stubs.calls == ["begin", "ask", "wait", "commit", "finish:succeeded", "drop"]
    assert stubs.finished[0].stats["streams"]["tally"]["status"] == "empty"


async def test_what_a_folder_kept_back_is_counted(env: WorkflowEnvironment) -> None:
    left = {"seen_before": 12, "still_changing": 1, "too_large": 0}
    stubs = Stubs(BridgeAnswer("succeeded", None, 1, 10, left))
    await run_sync(env, stubs)
    assert stubs.finished[0].stats["bridge"] == {"job_id": JOB, "pieces": 1, "bytes": 10, "left": left}


@pytest.mark.parametrize(
    ("answer", "ends"),
    [
        (BridgeAnswer("failed", "agent_offline"), SyncOutcome("failed", "agent_offline", None)),
        (
            BridgeAnswer("cancelled", "stopped_on_computer"),
            SyncOutcome("cancelled", "stopped_on_computer", None),
        ),
    ],
)
async def test_a_job_that_brings_nothing_ends_the_run(
    env: WorkflowEnvironment, answer: BridgeAnswer, ends: SyncOutcome
) -> None:
    stubs = Stubs(answer)
    _, outcome = await run_sync(env, stubs)
    assert outcome == ends
    assert stubs.calls == ["begin", "ask", "wait", f"finish:{ends.outcome}", "drop"]


async def test_what_is_never_asked_leaves_nothing_to_drop(env: WorkflowEnvironment) -> None:
    stubs = Stubs(BridgeAnswer("succeeded"))
    stubs.asked = BridgeAsked(None, "agent_revoked")
    _, outcome = await run_sync(env, stubs)
    assert outcome == SyncOutcome("failed", "agent_revoked", None) and stubs.calls == [
        "begin",
        "ask",
        "finish:failed",
    ]


async def test_a_broken_answer_fails_the_run(env: WorkflowEnvironment) -> None:
    stubs = Stubs(BridgeAnswer("succeeded", None, 2, 10))
    stubs.collected = BridgeCollected([], "broken_answer")
    _, outcome = await run_sync(env, stubs)
    assert outcome == SyncOutcome("failed", "broken_answer", None)
    assert stubs.calls == ["begin", "ask", "wait", "collect", "finish:failed", "drop"]


async def test_the_pieces_are_dropped_when_a_step_fails(env: WorkflowEnvironment) -> None:
    stubs = Stubs(BridgeAnswer("succeeded", None, 2, 10))
    stubs.fails = "hand_over"
    with pytest.raises(WorkflowFailureError):
        await run_sync(env, stubs)
    assert stubs.calls == ["begin", "ask", "wait", "collect", "hand_over", "drop", "finish:failed"]


async def test_a_drop_that_fails_does_not_fail_the_run(env: WorkflowEnvironment) -> None:
    stubs = Stubs(BridgeAnswer("unchanged"))
    stubs.fails = "drop"
    _, outcome = await run_sync(env, stubs)
    assert outcome.outcome == "succeeded" and stubs.calls[-1] == "drop"
