"""The sync of a database in an office (P5-T5b2, ADR-0178) on the time-skipping server with stand-in activities: asked
what it holds, then for its tables, its answers landed as a database's; the pieces dropped before the batch is
registered, whatever happened. And a look at what such a database holds."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from acquire_worker.contracts import (
    BEGIN_ACTIVITY,
    BRIDGE_ASK_ACTIVITY,
    BRIDGE_DROP_ACTIVITY,
    BRIDGE_EXTRACT_ACTIVITY,
    BRIDGE_LOOK_ACTIVITY,
    BRIDGE_TABLES_ACTIVITY,
    BRIDGE_TASK_QUEUE,
    BRIDGE_WAIT_ACTIVITY,
    COMMIT_ACTIVITY,
    FINISH_ACTIVITY,
    SYNC_REFUSED,
    SYNC_TASK_QUEUE,
    BeginResult,
    BridgeAnswer,
    BridgeAsked,
    BridgeJobInput,
    BridgeTables,
    BridgeTablesInput,
    CommitInput,
    CommitResult,
    ExtractResult,
    FinishInput,
    StreamOutcome,
    SyncOutcome,
)
from acquire_worker.workflows import WORKFLOWS
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    DISCOVER_SOURCE_WORKFLOW,
    PROFILE_BATCH_ACTIVITY,
    REGISTER_BATCH_ACTIVITY,
    REGISTRY_TASK_QUEUE,
    SYNC_SOURCE_WORKFLOW,
    DiscoverSourceInput,
    DiscoverSourceResult,
    ProfileBatchInput,
    ProfileBatchResult,
    RegisterBatchInput,
    RegisterBatchResult,
    SyncSourceInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

JOB, KEY = str(uuid.uuid4()), "tenants/t_abcdefghij/bronze/s/_manifests/b.json"
PANEL = {"wheels.db_page_rows": 1000}
GONE = StreamOutcome("gone", "failed", reason="not_found")
ORDERS = StreamOutcome("orders", "read", 2, 7, 1)


class Stubs:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answer = BridgeAnswer("succeeded", None, 2, 500)
        self.tables = BridgeTables([GONE], 6, 9000)
        self.extracted = ExtractResult("b", KEY, [ORDERS, GONE])
        self.asked_for: list[BridgeTablesInput] = []
        self.finished: list[FinishInput] = []
        self.restarts = 0
        self.fails: str | None = None

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if self.fails == name:
            raise ApplicationError("no", type=SYNC_REFUSED, non_retryable=True)

    def short(self) -> list[Any]:
        @activity.defn(name=BEGIN_ACTIVITY)
        async def begin(inp: SyncSourceInput) -> BeginResult:
            self._step("begin")
            return BeginResult(True, connector="postgres", version="1.0.0", bridge=True, tables=True)

        @activity.defn(name=BRIDGE_ASK_ACTIVITY)
        async def ask(inp: SyncSourceInput) -> BridgeAsked:
            self._step("ask")
            return BridgeAsked(JOB, None, 46 * 60, PANEL)

        @activity.defn(name=BRIDGE_DROP_ACTIVITY)
        async def drop(inp: BridgeJobInput) -> int:
            self._step("drop")
            return 8

        @activity.defn(name=COMMIT_ACTIVITY)
        async def commit(inp: CommitInput) -> CommitResult:
            self._step("commit")
            return CommitResult(1)

        @activity.defn(name=FINISH_ACTIVITY)
        async def finish(inp: FinishInput) -> SyncOutcome:
            self.calls.append(f"finish:{inp.outcome}")
            self.finished.append(inp)
            return SyncOutcome(inp.outcome, inp.reason, inp.stats.get("batch_id"))

        return [begin, ask, drop, commit, finish]

    def waiting(self) -> list[Any]:
        @activity.defn(name=BRIDGE_WAIT_ACTIVITY)
        async def wait(inp: BridgeJobInput) -> BridgeAnswer:
            self._step("wait")
            return self.answer

        @activity.defn(name=BRIDGE_TABLES_ACTIVITY)
        async def tables(inp: BridgeTablesInput) -> BridgeTables:
            if activity.info().attempt <= self.restarts:
                raise RuntimeError("the worker went away")
            self._step("tables")
            self.asked_for.append(inp)
            return self.tables

        return [wait, tables]

    def syncing(self) -> list[Any]:
        @activity.defn(name=BRIDGE_EXTRACT_ACTIVITY)
        async def extract(inp: BridgeTablesInput) -> ExtractResult:
            self._step("extract")
            self.asked_for.append(inp)
            return self.extracted

        return [extract]

    def registry(self) -> list[Any]:
        @activity.defn(name=REGISTER_BATCH_ACTIVITY)
        async def register(req: RegisterBatchInput) -> RegisterBatchResult:
            self._step("register")
            return RegisterBatchResult("b", 1, True)

        @activity.defn(name=PROFILE_BATCH_ACTIVITY)
        async def profile(req: ProfileBatchInput) -> ProfileBatchResult:
            self._step("profile")
            return ProfileBatchResult(req.batch_id, 0, 0, [])

        return [register, profile]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run_sync(env: WorkflowEnvironment, stubs: Stubs) -> tuple[SyncSourceInput, SyncOutcome]:
    inp = SyncSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4()))
    async with (
        Worker(env.client, task_queue=ACQUIRE_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.short()),
        Worker(env.client, task_queue=BRIDGE_TASK_QUEUE, activities=stubs.waiting()),
        Worker(env.client, task_queue=SYNC_TASK_QUEUE, activities=stubs.syncing()),
        Worker(env.client, task_queue=REGISTRY_TASK_QUEUE, activities=stubs.registry()),
    ):
        result: SyncOutcome = await env.client.execute_workflow(
            SYNC_SOURCE_WORKFLOW,
            inp,
            id=sync_workflow_id(inp.tenant_id, inp.source_id),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=SyncOutcome,
        )
    return inp, result


async def test_an_offices_tables_land_as_a_databases(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.restarts = 12  # more than any other activity's retries: a machine may take a night
    inp, outcome = await run_sync(env, stubs)
    assert outcome == SyncOutcome("partial", "not_found", "b")
    assert stubs.calls == [
        *("begin", "ask", "wait", "tables", "extract", "drop"),
        *("register", "commit", "finish:partial", "profile"),
    ]
    workflow_id = sync_workflow_id(inp.tenant_id, inp.source_id)
    first = BridgeTablesInput(BridgeJobInput(inp, JOB), PANEL, workflow_id)
    assert stubs.asked_for == [first, BridgeTablesInput(first.job, PANEL, workflow_id, [GONE])]
    stats = stubs.finished[0].stats
    assert stats["bridge"] == {"job_id": JOB, "pieces": 8, "bytes": 9500}
    assert (stats["connector"], stats["records"], stats["datasets"]) == ("postgres/1.0.0", 7, 1)
    assert stats["streams"]["gone"]["reason"] == "not_found"


@pytest.mark.parametrize(
    ("answer", "ends"),
    [
        (BridgeAnswer("failed", "unauthorized"), SyncOutcome("failed", "unauthorized", None)),
        (
            BridgeAnswer("cancelled", "stopped_on_computer"),
            SyncOutcome("cancelled", "stopped_on_computer", None),
        ),
    ],
)
async def test_a_machine_that_cannot_say_what_it_holds_is_asked_no_more(
    env: WorkflowEnvironment, answer: BridgeAnswer, ends: SyncOutcome
) -> None:
    stubs = Stubs()
    stubs.answer = answer
    assert (await run_sync(env, stubs))[1] == ends
    assert stubs.calls == ["begin", "ask", "wait", f"finish:{ends.outcome}", "drop"]


async def test_a_run_that_lands_nothing_says_why(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.tables = BridgeTables(reason="broken_answer")
    assert (await run_sync(env, stubs))[1] == SyncOutcome("failed", "broken_answer", None)
    assert stubs.calls == ["begin", "ask", "wait", "tables", "finish:failed", "drop"]

    stubs = Stubs()
    stubs.extracted = ExtractResult("b", None, [], check="broken_answer")
    assert (await run_sync(env, stubs))[1] == SyncOutcome("failed", "broken_answer", None)

    stubs = Stubs()  # the owner stopped it on the computer: nothing went wrong
    stopped = [StreamOutcome(name, "failed", reason="stopped_on_computer") for name in ("orders", "plans")]
    stubs.extracted = ExtractResult("b", None, stopped)
    assert (await run_sync(env, stubs))[1] == SyncOutcome("cancelled", "stopped_on_computer", None)

    stubs = Stubs()  # every table as it was
    stubs.extracted = ExtractResult("b", None, [StreamOutcome("orders", "empty")])
    assert (await run_sync(env, stubs))[1] == SyncOutcome("succeeded", None, None)
    assert stubs.calls[-2:] == ["drop", "finish:succeeded"]


async def test_the_pieces_are_dropped_when_a_step_fails(env: WorkflowEnvironment) -> None:
    for step in ("tables", "extract"):
        stubs = Stubs()
        stubs.fails = step
        with pytest.raises(WorkflowFailureError):
            await run_sync(env, stubs)
        assert stubs.calls[-3:] == [step, "drop", "finish:failed"]
        assert stubs.finished[0].reason == "REFUSED"


async def test_an_offices_database_is_looked_at_by_its_machine(env: WorkflowEnvironment) -> None:
    look = DiscoverSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), bridge=True)

    @activity.defn(name=BRIDGE_LOOK_ACTIVITY)
    async def looked(inp: DiscoverSourceInput) -> DiscoverSourceResult:
        assert inp == look and activity.info().attempt == 1
        return DiscoverSourceResult(False, "agent_busy")

    async with (
        Worker(env.client, task_queue=ACQUIRE_TASK_QUEUE, workflows=WORKFLOWS),
        Worker(env.client, task_queue=BRIDGE_TASK_QUEUE, activities=[looked]),
    ):
        out = await env.client.execute_workflow(
            DISCOVER_SOURCE_WORKFLOW,
            look,
            id=f"test-{uuid.uuid4()}",
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=DiscoverSourceResult,
        )
    assert out == DiscoverSourceResult(False, "agent_busy")
