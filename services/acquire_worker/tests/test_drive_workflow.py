"""A drive source's sync (P4-T8a, ADR-0147) on the time-skipping server with stand-in activities: the changed files
handed to the control worker, each ingest started as a child, and only then their versions kept."""

from __future__ import annotations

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
    COMMIT_FILES_ACTIVITY,
    EXTRACT_ACTIVITY,
    FINISH_ACTIVITY,
    SYNC_TASK_QUEUE,
    BeginResult,
    CommitFilesInput,
    CommitResult,
    ExtractInput,
    ExtractResult,
    FinishInput,
    StreamOutcome,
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
    drive_upload_id,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

INGESTED: list[IngestFileInput] = []


@workflow.defn(name=INGEST_FILE_WORKFLOW)
class StubIngest:
    """The parse worker's side: records what it was asked to ingest."""

    @workflow.run
    async def run(self, inp: IngestFileInput) -> None:
        INGESTED.append(inp)


def drive_file(run: str, key: str, version: str) -> DriveFile:
    upload = drive_upload_id(run, key, version)
    return DriveFile(
        upload, key, f"{key}.csv", version, 10, f"staging/drive/t_abcdefghij/{upload}", "text/csv"
    )


class Stubs:
    def __init__(self, inp: SyncSourceInput) -> None:
        self.calls: list[str] = []
        self.finished: list[FinishInput] = []
        self.handed: list[DriveFilesInput] = []
        self.kept: list[CommitFilesInput] = []
        self.files = [drive_file(inp.sync_run_id, "a", "v1"), drive_file(inp.sync_run_id, "b", "v7")]
        self.extracted = ExtractResult(
            "b",
            None,
            [StreamOutcome("files", "read", pages=3, records=2, logs={"not_found": 1})],
            files=self.files,
        )
        self.hand_over_error: Exception | None = None

    def activities(self) -> list[Any]:
        @activity.defn(name=BEGIN_ACTIVITY)
        async def begin(inp: SyncSourceInput) -> BeginResult:
            self.calls.append("begin")
            return BeginResult(True, connector="google_drive", version="1.0.0", oauth=True)

        @activity.defn(name=EXTRACT_ACTIVITY)
        async def extract(inp: ExtractInput) -> ExtractResult:
            self.calls.append("extract")
            return self.extracted

        @activity.defn(name=COMMIT_FILES_ACTIVITY)
        async def commit_files(inp: CommitFilesInput) -> CommitResult:
            self.calls.append("commit_files")
            self.kept.append(inp)
            return CommitResult(len(inp.files))

        @activity.defn(name=FINISH_ACTIVITY)
        async def finish(inp: FinishInput) -> SyncOutcome:
            self.calls.append(f"finish:{inp.outcome}")
            self.finished.append(inp)
            return SyncOutcome(inp.outcome, inp.reason, None)

        return [begin, extract, commit_files, finish]

    def control(self) -> list[Any]:
        @activity.defn(name=DRIVE_FILES_ACTIVITY)
        async def drive_files(inp: DriveFilesInput) -> DriveFilesResult:
            self.calls.append("hand_over")
            self.handed.append(inp)
            if self.hand_over_error is not None:
                raise self.hand_over_error
            return DriveFilesResult(
                [
                    IngestFileInput(f.upload_id, inp.org_id, inp.tenant_id, inp.source_id, "run")
                    for f in inp.files
                ]
            )

        return [drive_files]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


def sync_input() -> SyncSourceInput:
    return SyncSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4()))


async def run_sync(env: WorkflowEnvironment, stubs: Stubs, inp: SyncSourceInput) -> SyncOutcome:
    async with (
        Worker(env.client, task_queue=ACQUIRE_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()),
        Worker(env.client, task_queue=SYNC_TASK_QUEUE, activities=stubs.activities()),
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
        for ingest in stubs.handed[-1].files if stubs.handed else []:
            await env.client.get_workflow_handle(f"wf:ingest:{inp.tenant_id}:{ingest.upload_id}").result()
    return result


async def test_changed_files_are_handed_over_ingested_and_only_then_kept(env: WorkflowEnvironment) -> None:
    inp = sync_input()
    stubs = Stubs(inp)
    INGESTED.clear()
    # a file that could not be read leaves the run partial, by its reason
    assert await run_sync(env, stubs, inp) == SyncOutcome("partial", "not_found", None)
    assert stubs.calls == ["begin", "extract", "hand_over", "commit_files", "finish:partial"]
    assert stubs.handed == [
        DriveFilesInput(inp.org_id, inp.tenant_id, inp.source_id, inp.sync_run_id, stubs.files)
    ]
    assert stubs.kept == [CommitFilesInput(inp, "b", stubs.files)]
    assert sorted(i.upload_id for i in INGESTED) == sorted(f.upload_id for f in stubs.files)
    assert stubs.finished[0].stats["files"] == 2


async def test_versions_are_not_kept_when_the_hand_over_fails(env: WorkflowEnvironment) -> None:
    inp = sync_input()
    stubs = Stubs(inp)
    stubs.extracted = ExtractResult(
        "b", None, [StreamOutcome("files", "read", pages=2, records=2)], files=stubs.files
    )
    stubs.hand_over_error = ApplicationError("no", type="DriveFilesRefused", non_retryable=True)
    with pytest.raises(WorkflowFailureError):
        await run_sync(env, stubs, inp)
    assert "commit_files" not in stubs.calls and stubs.calls[-1] == "finish:failed"
