"""``ToolRunWorkflow`` on a real Temporal test server (time-skipping), with stub activities (P3-T7b2a, ADR-0088):
which attempts follow which, what Temporal retries on its own, and when the run is abandoned. And
``ScheduledToolRunWorkflow`` (P3-T7d1, ADR-0103): a firing runs the release that runs now as a child run, or nothing."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import (
    ABANDON_RUN_ACTIVITY,
    PREPARE_RUN_ACTIVITY,
    RUN_ATTEMPT_ACTIVITY,
    SCHEDULED_RUN_ACTIVITY,
    SCHEDULED_RUN_WORKFLOW,
    TOOL_RUN_REFUSED,
    TOOL_RUN_WORKFLOW,
    TOOLS_TASK_QUEUE,
    AttemptInput,
    PreparedRun,
    ScheduledRunInput,
    ToolRunInput,
    ToolRunResult,
)
from tool_runner.activities import refused
from tool_runner.workflows import WORKFLOWS

pytestmark = pytest.mark.integration

RUN = ToolRunInput(str(uuid.uuid4()), "t_abcdefghij", "run_" + "a" * 32, "ref.echo", "0.1.0", {"note": "hi"})
QUEUED = PreparedRun(RUN.run_id, "queued", None, attempts=3, timeout_s=60)
OK = ToolRunResult(RUN.run_id, "succeeded", 1, None, 0)
GAVE_UP = ToolRunResult(RUN.run_id, "failed", 1, "sandbox_unavailable", None)


def failed(number: int, failure: str = "tool_error", *, retryable: bool = True) -> ToolRunResult:
    return ToolRunResult(RUN.run_id, "failed", number, failure, 1, retryable=retryable)


@dataclass
class Script:
    """What each stub activity does, in order: a value to return or an exception to raise."""

    prepared: list[PreparedRun | BaseException] = field(default_factory=lambda: [QUEUED])
    attempts: list[ToolRunResult | BaseException] = field(default_factory=list)
    prepare_calls: int = 0
    attempt_calls: list[int] = field(default_factory=list)  # the attempt number of each call
    abandon_calls: int = 0
    release: str = "0.1.0"  # what tools.scheduled names ("": nothing runs)
    prepared_runs: list[ToolRunInput] = field(default_factory=list)

    def activities(self) -> list[Any]:
        @activity.defn(name=PREPARE_RUN_ACTIVITY)
        async def prepare(run: ToolRunInput) -> PreparedRun:
            self.prepare_calls += 1
            self.prepared_runs.append(run)
            step = self.prepared.pop(0) if len(self.prepared) > 1 else self.prepared[0]
            if isinstance(step, BaseException):
                raise step
            return step

        @activity.defn(name=RUN_ATTEMPT_ACTIVITY)
        async def attempt(inp: AttemptInput) -> ToolRunResult:
            self.attempt_calls.append(inp.attempt)
            step = self.attempts.pop(0) if len(self.attempts) > 1 else self.attempts[0]
            if isinstance(step, BaseException):
                raise step
            return step

        @activity.defn(name=ABANDON_RUN_ACTIVITY)
        async def abandon(run: ToolRunInput) -> ToolRunResult:
            self.abandon_calls += 1
            return GAVE_UP

        @activity.defn(name=SCHEDULED_RUN_ACTIVITY)
        async def scheduled(inp: ScheduledRunInput) -> str:
            return self.release

        return [prepare, attempt, abandon, scheduled]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run(env: WorkflowEnvironment, script: Script) -> ToolRunResult | WorkflowFailureError:
    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=script.activities()):
        try:
            result: ToolRunResult = await env.client.execute_workflow(
                TOOL_RUN_WORKFLOW,
                RUN,
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=ToolRunResult,
            )
        except WorkflowFailureError as exc:
            return exc
    return result


async def test_a_run_that_works_takes_one_attempt(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[OK])
    assert await run(env, script) == OK
    assert (script.prepare_calls, script.attempt_calls, script.abandon_calls) == (1, [1], 0)


async def test_a_retryable_failure_gets_the_next_attempt(env: WorkflowEnvironment) -> None:
    second = ToolRunResult(RUN.run_id, "succeeded", 2, None, 0)
    script = Script(attempts=[failed(1), second])
    assert await run(env, script) == second
    assert script.attempt_calls == [1, 2]


async def test_attempts_stop_at_the_runs_number(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[failed(1), failed(2), failed(3), OK])
    assert await run(env, script) == failed(3)
    assert script.attempt_calls == [1, 2, 3] and script.abandon_calls == 0


@pytest.mark.parametrize(
    "ending",
    [
        ToolRunResult(RUN.run_id, "timed_out", 1, "timeout", 137),
        ToolRunResult(RUN.run_id, "needs_data", 1, None, 10),
        failed(1, "invalid_result", retryable=False),
    ],
)
async def test_an_ending_another_attempt_cannot_fix_is_final(
    env: WorkflowEnvironment, ending: ToolRunResult
) -> None:
    script = Script(attempts=[ending, OK])
    assert await run(env, script) == ending
    assert script.attempt_calls == [1]


async def test_a_run_that_cannot_start_ends_after_prepare(env: WorkflowEnvironment) -> None:
    script = Script(prepared=[PreparedRun(RUN.run_id, "invalid_params", "invalid_params")], attempts=[OK])
    assert await run(env, script) == ToolRunResult(RUN.run_id, "invalid_params", 0, "invalid_params")
    assert script.attempt_calls == []


async def test_a_busy_launcher_is_retried_within_the_same_attempt(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[RuntimeError("busy"), RuntimeError("busy"), OK])
    assert await run(env, script) == OK
    assert script.attempt_calls == [1, 1, 1] and script.abandon_calls == 0


async def test_an_attempt_that_never_gets_through_is_abandoned(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[RuntimeError("the launcher is out of reach")])
    assert await run(env, script) == GAVE_UP
    assert script.attempt_calls == [1] * 6 and script.abandon_calls == 1


async def test_a_refused_attempt_is_abandoned_at_once(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[refused("the run was never prepared")])
    assert await run(env, script) == GAVE_UP
    assert script.attempt_calls == [1] and script.abandon_calls == 1


async def test_a_refusal_to_prepare_fails_the_workflow(env: WorkflowEnvironment) -> None:
    script = Script(prepared=[refused("no runnable version of this tool")])
    failure = await run(env, script)
    assert isinstance(failure, WorkflowFailureError) and script.prepare_calls == 1
    assert isinstance(failure.cause, ActivityError)
    cause = failure.cause.cause
    assert isinstance(cause, ApplicationError) and cause.type == TOOL_RUN_REFUSED
    assert script.attempt_calls == []


async def test_prepare_is_retried_when_the_tenant_db_is_away(env: WorkflowEnvironment) -> None:
    script = Script(prepared=[RuntimeError("connection refused"), QUEUED], attempts=[OK])
    assert await run(env, script) == OK
    assert script.prepare_calls == 2


FIRING = ScheduledRunInput(RUN.org_id, RUN.tenant_id, "ref.echo")


async def fire(env: WorkflowEnvironment, script: Script) -> Any:
    """One firing of the activation's schedule, as Temporal starts it (on the runner's own queue)."""
    async with Worker(
        env.client, task_queue=TOOLS_TASK_QUEUE, workflows=WORKFLOWS, activities=script.activities()
    ):
        return await env.client.execute_workflow(
            SCHEDULED_RUN_WORKFLOW,
            FIRING,
            id=f"wf:tool-schedule:{RUN.tenant_id}:ref.echo-2026-12-15T06:00:00Z",
            task_queue=TOOLS_TASK_QUEUE,
        )


async def test_a_firing_runs_the_release_that_runs_now_with_default_parameters(
    env: WorkflowEnvironment,
) -> None:
    script = Script(attempts=[OK], release="0.1.3")
    assert await fire(env, script) == {
        "run_id": RUN.run_id,  # what the stub attempt answers
        "status": "succeeded",
        "attempt": 1,
        "failure": None,
        "exit_code": 0,
        "retryable": False,
    }
    (child,) = script.prepared_runs
    assert (child.org_id, child.tenant_id, child.tool_id, child.version) == (
        RUN.org_id,
        RUN.tenant_id,
        "ref.echo",
        "0.1.3",
    )
    assert (child.params, child.trigger, child.triggered_by) == ({}, "schedule", "schedule")
    assert child.run_id.startswith("run_") and len(child.run_id) == 36 and child.run_id != RUN.run_id
    again = Script(attempts=[OK])
    await fire(env, again)
    assert again.prepared_runs[0].run_id != child.run_id  # each firing is a new run


async def test_a_firing_with_no_release_to_run_runs_nothing(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[OK], release="")
    assert await fire(env, script) is None
    assert (script.prepare_calls, script.attempt_calls) == (0, [])
