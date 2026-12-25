"""``SyncSourceWorkflow`` on a real Temporal test server (time-skipping) with stub activities: its paths, and how a
failed stream, a failed check, a refusal and an activity that keeps failing end the run (P4-T4b, ADR-0117 §3)."""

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
    COMMIT_ACTIVITY,
    EXTRACT_ACTIVITY,
    FINISH_ACTIVITY,
    INTERNAL_ERROR,
    REFUSED,
    SYNC_REFUSED,
    SYNC_TASK_QUEUE,
    BeginResult,
    CommitInput,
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
    HOST_KEY_CHANGED,
    HOST_KEY_CHANGED_ACTIVITY,
    MAPPING_TASK_QUEUE,
    MAPPING_WORKFLOW,
    PROFILE_BATCH_ACTIVITY,
    REGISTER_BATCH_ACTIVITY,
    REGISTRY_TASK_QUEUE,
    SYNC_SOURCE_WORKFLOW,
    HostKeyChangedInput,
    MappingInput,
    ProfileBatchInput,
    ProfileBatchResult,
    RegisterBatchInput,
    RegisterBatchResult,
    SyncSourceInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

KEY = "tenants/t_abcdefghij/bronze/s/_manifests/batch=b.json"
READ = [StreamOutcome("orders", "read", 2, 3, 2), StreamOutcome("customers", "read", 1, 1, 1)]
MAPPED: list[MappingInput] = []


@workflow.defn(name=MAPPING_WORKFLOW)
class StubMapping:
    """The mapping worker's side: records what it was asked to map."""

    @workflow.run
    async def run(self, inp: MappingInput) -> None:
        MAPPED.append(inp)


class Stubs:
    """Records every activity call; behaviour is set per test."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.finished: list[FinishInput] = []
        self.begun = BeginResult(True, connector="shop", version="1.0.0")
        self.extracted = ExtractResult("b", KEY, list(READ))
        self.extract_error: Exception | None = None
        self.commit_error: Exception | None = None
        self.profile_error: Exception | None = None
        self.profiled_ids: list[str] = []
        self.extract_inputs: list[ExtractInput] = []
        self.changed: list[HostKeyChangedInput] = []
        self.control_error: Exception | None = None

    def activities(self) -> list[Any]:
        @activity.defn(name=BEGIN_ACTIVITY)
        async def begin(inp: SyncSourceInput) -> BeginResult:
            self.calls.append("begin")
            return self.begun

        @activity.defn(name=EXTRACT_ACTIVITY)
        async def extract(inp: ExtractInput) -> ExtractResult:
            self.calls.append("extract")
            self.extract_inputs.append(inp)
            if self.extract_error is not None:
                raise self.extract_error
            return self.extracted

        @activity.defn(name=COMMIT_ACTIVITY)
        async def commit(inp: CommitInput) -> CommitResult:
            self.calls.append("commit")
            if self.commit_error is not None:
                raise self.commit_error
            return CommitResult(2)

        @activity.defn(name=FINISH_ACTIVITY)
        async def finish(inp: FinishInput) -> SyncOutcome:
            self.calls.append(f"finish:{inp.outcome}")
            self.finished.append(inp)
            return SyncOutcome(inp.outcome, inp.reason, inp.stats.get("batch_id"))

        return [begin, extract, commit, finish]

    def registry(self) -> list[Any]:
        @activity.defn(name=REGISTER_BATCH_ACTIVITY)
        async def register(req: RegisterBatchInput) -> RegisterBatchResult:
            self.calls.append("register")
            assert req.manifest_key == KEY
            return RegisterBatchResult("b", 3, True)

        @activity.defn(name=PROFILE_BATCH_ACTIVITY)
        async def profile(req: ProfileBatchInput) -> ProfileBatchResult:
            self.calls.append("profile")
            if self.profile_error is not None:
                raise self.profile_error
            return ProfileBatchResult(req.batch_id, len(self.profiled_ids), 0, list(self.profiled_ids))

        return [register, profile]

    def control(self) -> list[Any]:
        @activity.defn(name=HOST_KEY_CHANGED_ACTIVITY)
        async def changed(inp: HostKeyChangedInput) -> bool:
            self.calls.append("host_key_changed")
            self.changed.append(inp)
            if self.control_error is not None:
                raise self.control_error
            return True

        return [changed]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


def sync_input() -> SyncSourceInput:
    return SyncSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4()))


async def run_sync(env: WorkflowEnvironment, stubs: Stubs, inp: SyncSourceInput | None = None) -> SyncOutcome:
    inp = inp or sync_input()
    workflow_id = sync_workflow_id(inp.tenant_id, inp.source_id)
    async with (
        Worker(env.client, task_queue=ACQUIRE_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()),
        Worker(env.client, task_queue=SYNC_TASK_QUEUE, activities=stubs.activities()),
        Worker(env.client, task_queue=REGISTRY_TASK_QUEUE, activities=stubs.registry()),
        Worker(env.client, task_queue=CONTROL_TASK_QUEUE, activities=stubs.control()),
        Worker(
            env.client,
            task_queue=MAPPING_TASK_QUEUE,
            workflows=[StubMapping],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result: SyncOutcome = await env.client.execute_workflow(
            SYNC_SOURCE_WORKFLOW, inp, id=workflow_id, task_queue=ACQUIRE_TASK_QUEUE, result_type=SyncOutcome
        )
        for dataset_id in stubs.profiled_ids:  # the run does not wait for its mappings; the test does
            await env.client.get_workflow_handle(f"mapping-{dataset_id}").result()
        stubs.calls.append(f"step:{await env.client.get_workflow_handle(workflow_id).query('progress')}")
    return result


async def test_a_sync_registers_commits_finishes_then_profiles_and_maps(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.profiled_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    inp = sync_input()
    MAPPED.clear()
    assert await run_sync(env, stubs, inp) == SyncOutcome("succeeded", None, "b")
    assert stubs.calls == [
        "begin",
        "extract",
        "register",
        "commit",
        "finish:succeeded",
        "profile",
        "step:done",
    ]
    assert stubs.extract_inputs == [ExtractInput(inp, sync_workflow_id(inp.tenant_id, inp.source_id))]
    stats = stubs.finished[0].stats
    assert stats["connector"] == "shop/1.0.0" and (stats["batch_id"], stats["datasets"]) == ("b", 3)
    assert stats["records"] == sum(s["records"] for s in stats["streams"].values() if s["status"] == "read")
    assert stats["streams"]["orders"] == {
        "status": "read",
        "pages": 2,
        "records": 3,
        "tables": 2,
        "reason": None,
        "logs": {},
    }
    assert sorted(m.dataset_id for m in MAPPED) == sorted(stubs.profiled_ids)
    assert {(m.org_id, m.tenant_id) for m in MAPPED} == {(inp.org_id, inp.tenant_id)}


async def test_a_failed_stream_makes_the_run_partial(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.extracted = ExtractResult(
        "b", KEY, [READ[0], StreamOutcome("customers", "failed", reason="rate_limited")]
    )
    assert await run_sync(env, stubs) == SyncOutcome("partial", "rate_limited", "b")
    assert stubs.calls[:5] == ["begin", "extract", "register", "commit", "finish:partial"]


async def test_a_failed_check_fails_the_run_and_registers_nothing(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.extracted = ExtractResult("b", None, [], check="unauthorized")
    assert await run_sync(env, stubs) == SyncOutcome("failed", "unauthorized", None)
    assert stubs.calls == ["begin", "extract", "finish:failed", "step:failed"]


async def test_another_host_key_stops_the_source_and_ends_the_run_whatever_becomes_of_that(
    env: WorkflowEnvironment,
) -> None:
    """ADR-0175: seen by the check, or by a table's session after the server was replaced under a sync."""
    stubs, inp = Stubs(), sync_input()
    stubs.extracted = ExtractResult("b", None, [], check=HOST_KEY_CHANGED)
    assert await run_sync(env, stubs, inp) == SyncOutcome("failed", HOST_KEY_CHANGED, None)
    assert stubs.changed == [HostKeyChangedInput(inp.org_id, inp.tenant_id, inp.source_id)]
    assert stubs.calls == ["begin", "extract", "host_key_changed", "finish:failed", "step:failed"]

    stubs = Stubs()
    stubs.extracted = ExtractResult(
        "b", KEY, [READ[0], StreamOutcome("x", "failed", reason=HOST_KEY_CHANGED)]
    )
    stubs.control_error = RuntimeError("the control database was unreachable")
    assert await run_sync(env, stubs) == SyncOutcome("partial", HOST_KEY_CHANGED, "b")
    assert stubs.calls.count("host_key_changed") > 1 and "commit" in stubs.calls


@pytest.mark.parametrize(
    ("streams", "outcome", "reason"),
    [
        ([StreamOutcome("orders", "empty", 1)], "succeeded", None),  # nothing new: nothing to register
        (
            [StreamOutcome("orders", "empty", 1), StreamOutcome("x", "failed", reason="invalid_settings")],
            "succeeded",
            "invalid_settings",
        ),
        ([StreamOutcome("orders", "failed", reason="vendor_error")], "failed", "vendor_error"),
    ],
)
async def test_a_sync_that_landed_nothing(
    env: WorkflowEnvironment, streams: list[StreamOutcome], outcome: str, reason: str | None
) -> None:
    stubs = Stubs()
    stubs.extracted = ExtractResult("b", None, streams)
    assert await run_sync(env, stubs) == SyncOutcome(outcome, reason, None)  # type: ignore[arg-type]
    assert stubs.calls == ["begin", "extract", f"finish:{outcome}", f"step:{outcome}"]


async def test_a_run_that_is_not_ours_is_skipped_or_ended(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.begun = BeginResult(False, None, "run_succeeded")
    assert await run_sync(env, stubs) == SyncOutcome("skipped", "run_succeeded")
    assert stubs.calls == ["begin", "step:begin"]

    stubs = Stubs()
    stubs.begun = BeginResult(False, "cancelled", "source_paused")
    assert await run_sync(env, stubs) == SyncOutcome("cancelled", "source_paused", None)
    assert stubs.calls == ["begin", "finish:cancelled", "step:cancelled"]


async def test_a_refusal_fails_the_run_as_refused_without_retrying(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.extract_error = ApplicationError(
        "the source has no credential", type=SYNC_REFUSED, non_retryable=True
    )
    with pytest.raises(WorkflowFailureError):
        await run_sync(env, stubs)
    assert stubs.calls == ["begin", "extract", "finish:failed"]
    assert (stubs.finished[0].reason, stubs.finished[0].stats) == (REFUSED, {})


async def test_an_activity_that_keeps_failing_fails_the_run(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.commit_error = RuntimeError("the database went away")
    with pytest.raises(WorkflowFailureError):
        await run_sync(env, stubs)
    assert stubs.calls.count("commit") == 8  # RETRY's attempts, then the run's end
    assert stubs.calls[-1] == "finish:failed" and stubs.finished[0].reason == INTERNAL_ERROR


async def test_profiling_never_fails_a_committed_sync(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.profile_error = ApplicationError("no profile", non_retryable=True)
    assert await run_sync(env, stubs) == SyncOutcome("succeeded", None, "b")
    assert stubs.calls[-3:] == ["finish:succeeded", "profile", "step:done"]
