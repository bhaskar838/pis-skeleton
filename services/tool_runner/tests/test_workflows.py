"""``ToolRunWorkflow`` on a real Temporal test server (time-skipping), with stub activities (P3-T7b2a, ADR-0088):
which attempts follow which, what Temporal retries on its own, and when the run is abandoned; the quota's check
on the control worker's queue when the attempts are over (P3-T7d2, ADR-0104). And ``ScheduledToolRunWorkflow``
(P3-T7d1, ADR-0103): a firing runs the release that runs now as a child run, or nothing. ``ProposalDecisionWorkflow``
(P3-T8c1, ADR-0106) and ``InsightPinWorkflow`` (P3-T8c2, ADR-0107): the activity's answer, a passing failure
retried, a refusal not. ``ContractTestWorkflow`` (P3-T2b2, ADR-0111): each case against its fixture's database, the
report kept, nothing run past a broken manifest, no report when a case never ran."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import (
    ABANDON_RUN_ACTIVITY,
    CONTRACT_CASE_ACTIVITY,
    CONTRACT_CASES_ACTIVITY,
    CONTRACT_FIXTURES_ACTIVITY,
    CONTRACT_RECORD_ACTIVITY,
    CONTRACT_TEST_WORKFLOW,
    CONTROL_TASK_QUEUE,
    DECIDE_PROPOSAL_ACTIVITY,
    INSIGHT_PIN_WORKFLOW,
    PIN_INSIGHT_ACTIVITY,
    PREPARE_RUN_ACTIVITY,
    PROPOSAL_DECISION_WORKFLOW,
    RUN_ATTEMPT_ACTIVITY,
    SANDBOX_MINUTES_ACTIVITY,
    SCHEDULED_RUN_ACTIVITY,
    SCHEDULED_RUN_WORKFLOW,
    TOOL_RUN_REFUSED,
    TOOL_RUN_WORKFLOW,
    TOOLS_TASK_QUEUE,
    AttemptInput,
    ContractCaseInput,
    ContractFixturesInput,
    ContractRecordInput,
    ContractTestInput,
    InsightPinInput,
    InsightPinResult,
    PreparedRun,
    ProposalDecisionInput,
    ProposalDecisionResult,
    SandboxMinutesInput,
    ScheduledRunInput,
    ToolRunInput,
    ToolRunResult,
    contract_test_id,
)
from tool_runner import proposals
from tool_runner.activities import refused
from tool_runner.workflows import MINUTES_WAIT, RESULTS_WORKFLOWS, WORKFLOWS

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
    minutes: str | BaseException = ""  # what toolkit.sandbox_minutes answers on the control queue
    minutes_calls: list[SandboxMinutesInput] = field(default_factory=list)

    def control(self) -> list[Any]:
        @activity.defn(name=SANDBOX_MINUTES_ACTIVITY)
        async def sandbox_minutes(inp: SandboxMinutesInput) -> str:
            self.minutes_calls.append(inp)
            if isinstance(self.minutes, BaseException):
                raise self.minutes
            return self.minutes

        return [sandbox_minutes]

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


def control(env: WorkflowEnvironment, script: Script) -> Worker:
    """The control worker's queue, with the quota's check."""
    return Worker(env.client, task_queue=CONTROL_TASK_QUEUE, activities=script.control())


async def run(env: WorkflowEnvironment, script: Script) -> ToolRunResult | WorkflowFailureError:
    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with (
        control(env, script),
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=script.activities()),
    ):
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
    assert script.minutes_calls == [
        SandboxMinutesInput(RUN.org_id, RUN.tenant_id)
    ]  # once, after the attempts


async def test_the_quota_is_checked_after_the_last_attempt_only(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[failed(1), failed(2), failed(3)], minutes="alert")
    assert await run(env, script) == failed(3)
    assert len(script.minutes_calls) == 1


async def test_a_quota_check_that_fails_leaves_the_run_as_it_ended(env: WorkflowEnvironment) -> None:
    broken = Script(attempts=[OK], minutes=RuntimeError("the Control DB is away"))
    assert await run(env, broken) == OK
    assert len(broken.minutes_calls) == 3  # retried a little, then given up
    refused_check = Script(attempts=[OK], minutes=ApplicationError("no", non_retryable=True))
    assert await run(env, refused_check) == OK
    assert len(refused_check.minutes_calls) == 1


async def test_the_check_waits_for_the_control_worker_a_few_minutes_at_most(env: WorkflowEnvironment) -> None:
    # with nobody on the control queue, Temporal ends the check after MINUTES_WAIT and the run ends as it would have
    # (the test server does not skip time while an activity waits for a worker, so the options are what is checked)
    script = Script(attempts=[OK])
    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with (
        control(env, script),
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=script.activities()),
    ):
        handle = await env.client.start_workflow(
            TOOL_RUN_WORKFLOW, RUN, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=ToolRunResult
        )
        assert await handle.result() == OK
        history = await handle.fetch_history()
    (scheduled,) = [
        e.activity_task_scheduled_event_attributes
        for e in history.events
        if e.HasField("activity_task_scheduled_event_attributes")
        and e.activity_task_scheduled_event_attributes.activity_type.name == SANDBOX_MINUTES_ACTIVITY
    ]
    assert scheduled.task_queue.name == CONTROL_TASK_QUEUE
    assert scheduled.schedule_to_close_timeout.ToTimedelta() == MINUTES_WAIT == timedelta(minutes=5)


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
    assert script.attempt_calls == [] and script.minutes_calls == []  # no sandbox, no minutes


async def test_a_busy_launcher_is_retried_within_the_same_attempt(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[RuntimeError("busy"), RuntimeError("busy"), OK])
    assert await run(env, script) == OK
    assert script.attempt_calls == [1, 1, 1] and script.abandon_calls == 0


async def test_an_attempt_that_never_gets_through_is_abandoned(env: WorkflowEnvironment) -> None:
    script = Script(attempts=[RuntimeError("the launcher is out of reach")])
    assert await run(env, script) == GAVE_UP
    assert script.attempt_calls == [1] * 6 and script.abandon_calls == 1
    assert len(script.minutes_calls) == 1  # an attempt that got partway may have used some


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
    async with (
        control(env, script),
        Worker(env.client, task_queue=TOOLS_TASK_QUEUE, workflows=WORKFLOWS, activities=script.activities()),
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


# ---------------------------------------------------------------- ProposalDecisionWorkflow (P3-T8c1, ADR-0106)

DECIDING = ProposalDecisionInput(
    str(uuid.uuid4()),
    "t_abcdefghij",
    str(uuid.uuid4()),
    str(uuid.uuid4()),
    "approve",
    str(uuid.uuid4()),
    True,
    True,
)


async def decide(
    env: WorkflowEnvironment, answers: list[ProposalDecisionResult | BaseException]
) -> tuple[ProposalDecisionResult | WorkflowFailureError, int]:
    calls: list[ProposalDecisionInput] = []

    @activity.defn(name=DECIDE_PROPOSAL_ACTIVITY)
    async def decide_proposal(inp: ProposalDecisionInput) -> ProposalDecisionResult:
        calls.append(inp)
        answer = answers[min(len(calls), len(answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    queue = f"r-{uuid.uuid4().hex[:8]}"
    async with Worker(
        env.client, task_queue=queue, workflows=RESULTS_WORKFLOWS, activities=[decide_proposal]
    ):
        try:
            result: ProposalDecisionResult = await env.client.execute_workflow(
                PROPOSAL_DECISION_WORKFLOW,
                DECIDING,
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=ProposalDecisionResult,
            )
        except WorkflowFailureError as exc:
            return exc, len(calls)
    assert all(c == DECIDING for c in calls)
    return result, len(calls)


async def test_a_decision_is_the_activitys_answer_and_a_passing_failure_is_retried(
    env: WorkflowEnvironment,
) -> None:
    done = ProposalDecisionResult("decided", "approved", 2, 1, 1, "run_" + "a" * 32, "ref.action")
    assert await decide(env, [done]) == (done, 1)
    assert await decide(env, [RuntimeError("tenant DB busy"), done]) == (done, 2)


async def test_a_refused_decision_is_not_retried(env: WorkflowEnvironment) -> None:
    failure, calls = await decide(env, [proposals.refused("no credentials")])
    assert isinstance(failure, WorkflowFailureError) and calls == 1


# ---------------------------------------------------------------- InsightPinWorkflow (P3-T8c2, ADR-0107)

PINNING = InsightPinInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), True, str(uuid.uuid4()))


async def pin(
    env: WorkflowEnvironment, answers: list[InsightPinResult | BaseException]
) -> tuple[InsightPinResult | WorkflowFailureError, int]:
    calls: list[InsightPinInput] = []

    @activity.defn(name=PIN_INSIGHT_ACTIVITY)
    async def pin_insight(inp: InsightPinInput) -> InsightPinResult:
        calls.append(inp)
        answer = answers[min(len(calls), len(answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    queue = f"p-{uuid.uuid4().hex[:8]}"
    async with Worker(env.client, task_queue=queue, workflows=RESULTS_WORKFLOWS, activities=[pin_insight]):
        try:
            result: InsightPinResult = await env.client.execute_workflow(
                INSIGHT_PIN_WORKFLOW,
                PINNING,
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=InsightPinResult,
            )
        except WorkflowFailureError as exc:
            return exc, len(calls)
    assert all(c == PINNING for c in calls)
    return result, len(calls)


async def test_a_pin_is_the_activitys_answer_and_a_passing_failure_is_retried(
    env: WorkflowEnvironment,
) -> None:
    done = InsightPinResult("pinned", "run_" + "a" * 32, "ref.echo")
    assert await pin(env, [done]) == (done, 1)
    assert await pin(env, [RuntimeError("tenant DB busy"), done]) == (done, 2)


async def test_a_refused_pin_is_not_retried(env: WorkflowEnvironment) -> None:
    failure, calls = await pin(env, [proposals.refused("no credentials")])
    assert isinstance(failure, WorkflowFailureError) and calls == 1


# --------------------------------------------------------------------------- the contract test (P3-T2b2, ADR-0111)
FIXTURE_TENANTS = {"empty": "t_fx00000001", "tenant_a": "t_fx00000002"}


def case_report(name: str, passed: bool = True, outcome: str = "succeeded") -> dict[str, Any]:
    return {"case": name, "passed": passed, "outcome": outcome, "errors": [], "notes": [], "seconds": 1.0}


@dataclass
class ContractScript:
    manifest_passed: bool = True
    broken_case: str | None = None  # a case that breaks the contract
    lost_case: str | None = None  # a case the launcher never runs (out of reach every time)
    ran: list[ContractCaseInput] = field(default_factory=list)
    recorded: list[ContractRecordInput] = field(default_factory=list)

    def tools(self) -> list[Any]:
        @activity.defn(name=CONTRACT_CASES_ACTIVITY)
        async def cases(inp: ContractTestInput) -> dict[str, Any]:
            manifest = case_report(
                "manifest", self.manifest_passed, "checked" if self.manifest_passed else "broken"
            )
            if not self.manifest_passed:
                skipped = [case_report(f, False, "skipped") for f in FIXTURE_TENANTS]
                return {"manifest": manifest, "runs": [], "skipped": skipped, "timeout_s": 0}
            runs = [{"name": f, "fixture": f, "params": {}, "refused": False} for f in FIXTURE_TENANTS]
            runs.append({"name": "params", "fixture": "empty", "params": {"note": 0}, "refused": True})
            return {"manifest": manifest, "runs": runs, "skipped": [], "timeout_s": 60}

        @activity.defn(name=CONTRACT_CASE_ACTIVITY)
        async def case(inp: ContractCaseInput) -> dict[str, Any]:
            self.ran.append(inp)
            name = inp.case["name"]
            if name == self.lost_case:
                raise ApplicationError("the launcher is out of reach")
            if name == self.broken_case:
                return case_report(name, False, "failed")
            return case_report(name, True, "invalid_params" if inp.case["refused"] else "succeeded")

        return [cases, case]

    def control(self) -> list[Any]:
        @activity.defn(name=CONTRACT_FIXTURES_ACTIVITY)
        async def fixtures(inp: ContractFixturesInput) -> dict[str, str]:
            return dict(FIXTURE_TENANTS)

        @activity.defn(name=CONTRACT_RECORD_ACTIVITY)
        async def record(inp: ContractRecordInput) -> bool:
            self.recorded.append(inp)
            return all(c["passed"] for c in inp.cases)

        return [fixtures, record]


async def contract_test(env: WorkflowEnvironment, script: ContractScript) -> bool | WorkflowFailureError:
    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with (
        Worker(env.client, task_queue=CONTROL_TASK_QUEUE, activities=script.control()),
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=script.tools()),
    ):
        try:
            passed: bool = await env.client.execute_workflow(
                CONTRACT_TEST_WORKFLOW,
                ContractTestInput("ref.echo", "0.1.0"),
                id=contract_test_id("ref.echo", f"0.1.{uuid.uuid4().int % 1000}"),
                task_queue=queue,
                result_type=bool,
            )
        except WorkflowFailureError as exc:
            return exc
    return passed


async def test_every_case_runs_against_its_fixtures_database_and_the_report_is_kept(
    env: WorkflowEnvironment,
) -> None:
    script = ContractScript()
    assert await contract_test(env, script) is True
    assert [(c.case["name"], c.tenant_id) for c in script.ran] == [
        ("empty", "t_fx00000001"),
        ("tenant_a", "t_fx00000002"),
        ("params", "t_fx00000001"),
    ]
    (recorded,) = script.recorded
    assert (recorded.tool_id, recorded.version) == ("ref.echo", "0.1.0")
    assert [c["case"] for c in recorded.cases] == ["manifest", "empty", "tenant_a", "params"]


async def test_a_broken_case_is_recorded_as_failing(env: WorkflowEnvironment) -> None:
    script = ContractScript(broken_case="tenant_a")
    assert await contract_test(env, script) is False
    assert [c["passed"] for c in script.recorded[0].cases] == [True, True, False, True]


async def test_a_broken_manifest_runs_nothing(env: WorkflowEnvironment) -> None:
    script = ContractScript(manifest_passed=False)
    assert await contract_test(env, script) is False
    assert script.ran == []
    assert [c["outcome"] for c in script.recorded[0].cases] == ["broken", "skipped", "skipped"]


async def test_a_case_that_never_runs_leaves_no_report(env: WorkflowEnvironment) -> None:
    script = ContractScript(lost_case="tenant_a")
    failed = await contract_test(env, script)
    assert isinstance(failed, WorkflowFailureError)
    assert [c.case["name"] for c in script.ran].count("tenant_a") == 6  # ATTEMPT_RETRY's attempts
    assert script.recorded == []  # the version stays as it was, without a report
