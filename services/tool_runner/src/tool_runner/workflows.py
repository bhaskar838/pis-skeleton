"""``ToolRunWorkflow`` (P3-T7b2, ADR-0088): one run of one tool version for one tenant, on queue ``tools``.

``tools.prepare`` records the run; a run that cannot start (``invalid_params``, a compute above the panel's caps)
ends there. Then up to ``attempts`` attempts (one plus the manifest's retries, capped by the panel), each one
``tools.attempt``: another follows only when the last one failed in a way another may fix (the tool's own error, the
sandbox lost), after ``BACKOFF`` times the attempt's number. ``needs_data``, ``invalid_params``, a timeout, running
out of memory and a result that breaks the contract are never retried.

An attempt's activity is retried by Temporal on its own when the launcher is busy or out of reach (those do not count
as attempts); when every try failed, ``tools.abandon`` records the run as failed, so no row stays ``running``. A
refusal (no runnable version, no credentials) is not retried. Whoever starts the workflow names it after the run,
``wf:tool-run:<tenant>:<run ID>`` (SPEC §12, ADR-0089). Activities are referenced by name; this module imports no I/O
code.

When a run's attempts are over, the workflow asks the control worker for ``toolkit.sandbox_minutes`` (P3-T7d2,
ADR-0104): whether the organisation's minutes this month reached 80% or all of its quota, which it tells the people
who manage its tools, once each. The run's state is kept by then; a check that fails or finds no control worker
within ``MINUTES_WAIT`` is logged and the run ends as it would have. Runs that started before it existed
(``MINUTES_PATCH``) end without it.

``ScheduledToolRunWorkflow`` (P3-T7d1, ADR-0103) is what an activation's Temporal Schedule starts: ``tools.scheduled``
names the release that runs now, and the workflow runs it as a child ``ToolRunWorkflow`` with the tool's default
parameters under a new run ID, and waits for it, so the schedule's overlap policy skips a firing while the last run
still goes on.

``ProposalDecisionWorkflow`` (P3-T8c1, ADR-0106), on queue ``results``: one person's decision about an action
proposal, which control-api waits for. ``results.decide_proposal`` stores it with the governance rules applied; a
refusal (credentials, a malformed input) is not retried, and control-api gives up after its own wait.

``InsightPinWorkflow`` (P3-T8c2, ADR-0107), on queue ``results``: pinning or unpinning an insight for the
organisation, which control-api waits for, with the same timeout and retries.

``ContractTestWorkflow`` (P3-T2b2, ADR-0111), on queue ``tools``: the contract test of an imported version.
``tools.contract_cases`` checks the manifest and names the runs; ``contract.fixtures`` (the control worker) names each
fixture's database; ``tools.contract_case`` runs and judges each case in turn, retried when the launcher is busy or
out of reach; ``contract.record`` (the control worker) keeps the report and rejects a version that failed. A case that
could not run after its retries fails the workflow without a report: the version stays as it was.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from dcs_common.ids import workflow_id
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
        SCHEDULE_TRIGGER,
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
    )

PREPARE_TIMEOUT = timedelta(minutes=2)
ABANDON_TIMEOUT = timedelta(minutes=1)
ATTEMPT_MARGIN = timedelta(minutes=10)  # pulling the image, making and removing the sandbox, reading /dcs/out
HEARTBEAT_TIMEOUT = timedelta(minutes=1)
BACKOFF = timedelta(seconds=30)  # times the attempt's number, between attempts
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=5,
    non_retryable_error_types=[TOOL_RUN_REFUSED],
)
ATTEMPT_RETRY = RetryPolicy(  # the launcher busy or out of reach; not an attempt of the tool's
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=6,
    non_retryable_error_types=[TOOL_RUN_REFUSED],
)
MINUTES_PATCH = "sandbox-minutes-alert"  # P3-T7d2: before it, a run ended with its last attempt
MINUTES_WAIT = timedelta(minutes=5)  # the control worker's queue included
MINUTES_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_attempts=3)
ABANDON_RETRY = RetryPolicy(  # until the tenant DB answers: the row must not stay running
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
    non_retryable_error_types=[TOOL_RUN_REFUSED],
)


@workflow.defn(name=TOOL_RUN_WORKFLOW)
class ToolRunWorkflow:
    @workflow.run
    async def run(self, inp: ToolRunInput) -> ToolRunResult:
        prepared: PreparedRun = await workflow.execute_activity(
            PREPARE_RUN_ACTIVITY,
            inp,
            result_type=PreparedRun,
            start_to_close_timeout=PREPARE_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        if prepared.status != "queued":
            return ToolRunResult(inp.run_id, prepared.status, 0, prepared.failure)
        result = ToolRunResult(inp.run_id, "queued", 0)
        for number in range(1, prepared.attempts + 1):
            if number > 1:
                await workflow.sleep(BACKOFF * (number - 1))
            try:
                result = await workflow.execute_activity(
                    RUN_ATTEMPT_ACTIVITY,
                    AttemptInput(inp, number),
                    result_type=ToolRunResult,
                    start_to_close_timeout=timedelta(seconds=prepared.timeout_s) + ATTEMPT_MARGIN,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=ATTEMPT_RETRY,
                )
            except ActivityError:
                abandoned: ToolRunResult = await workflow.execute_activity(
                    ABANDON_RUN_ACTIVITY,
                    inp,
                    result_type=ToolRunResult,
                    start_to_close_timeout=ABANDON_TIMEOUT,
                    retry_policy=ABANDON_RETRY,
                )
                await self._minutes(inp)
                return abandoned
            if not result.retryable:
                break
        await self._minutes(inp)
        return result

    async def _minutes(self, inp: ToolRunInput) -> None:
        """The quota's alerts, by the control worker; never what the run ends with."""
        if not workflow.patched(MINUTES_PATCH):
            return
        try:
            await workflow.execute_activity(
                SANDBOX_MINUTES_ACTIVITY,
                SandboxMinutesInput(inp.org_id, inp.tenant_id),
                result_type=str,
                task_queue=CONTROL_TASK_QUEUE,
                schedule_to_close_timeout=MINUTES_WAIT,
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=MINUTES_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("sandbox minutes not checked")


@workflow.defn(name=SCHEDULED_RUN_WORKFLOW)
class ScheduledToolRunWorkflow:
    @workflow.run
    async def run(self, inp: ScheduledRunInput) -> ToolRunResult | None:
        version: str = await workflow.execute_activity(
            SCHEDULED_RUN_ACTIVITY,
            inp,
            result_type=str,
            start_to_close_timeout=PREPARE_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        if not version:
            return None  # paused, out of the toolkit, or no release: this firing runs nothing
        run_id = f"run_{workflow.uuid4().hex}"
        run = ToolRunInput(
            inp.org_id,
            inp.tenant_id,
            run_id,
            inp.tool_id,
            version,
            {},
            trigger=SCHEDULE_TRIGGER,
            triggered_by=SCHEDULE_TRIGGER,
        )
        result: ToolRunResult = await workflow.execute_child_workflow(
            TOOL_RUN_WORKFLOW,
            run,
            id=workflow_id("tool-run", inp.tenant_id, run_id),
            task_queue=TOOLS_TASK_QUEUE,
            result_type=ToolRunResult,
            parent_close_policy=workflow.ParentClosePolicy.ABANDON,  # a run once started ends on its own terms
        )
        return result


DECIDE_TIMEOUT = timedelta(seconds=10)
DECIDE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=5),
    maximum_attempts=3,
    non_retryable_error_types=[TOOL_RUN_REFUSED],
)


@workflow.defn(name=PROPOSAL_DECISION_WORKFLOW)
class ProposalDecisionWorkflow:
    @workflow.run
    async def run(self, inp: ProposalDecisionInput) -> ProposalDecisionResult:
        result: ProposalDecisionResult = await workflow.execute_activity(
            DECIDE_PROPOSAL_ACTIVITY,
            inp,
            result_type=ProposalDecisionResult,
            start_to_close_timeout=DECIDE_TIMEOUT,
            retry_policy=DECIDE_RETRY,
        )
        return result


@workflow.defn(name=INSIGHT_PIN_WORKFLOW)
class InsightPinWorkflow:
    @workflow.run
    async def run(self, inp: InsightPinInput) -> InsightPinResult:
        result: InsightPinResult = await workflow.execute_activity(
            PIN_INSIGHT_ACTIVITY,
            inp,
            result_type=InsightPinResult,
            start_to_close_timeout=DECIDE_TIMEOUT,
            retry_policy=DECIDE_RETRY,
        )
        return result


FIXTURES_TIMEOUT = timedelta(minutes=10)  # building a fixture's database, the first time


@workflow.defn(name=CONTRACT_TEST_WORKFLOW)
class ContractTestWorkflow:
    @workflow.run
    async def run(self, inp: ContractTestInput) -> bool:
        cases: dict[str, Any] = await workflow.execute_activity(
            CONTRACT_CASES_ACTIVITY,
            inp,
            result_type=dict,
            start_to_close_timeout=PREPARE_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        reports: list[dict[str, Any]] = [cases["manifest"], *cases["skipped"]]
        if cases["runs"]:
            tenants: dict[str, str] = await workflow.execute_activity(
                CONTRACT_FIXTURES_ACTIVITY,
                ContractFixturesInput(),
                task_queue=CONTROL_TASK_QUEUE,
                result_type=dict,
                start_to_close_timeout=FIXTURES_TIMEOUT,
                retry_policy=STEP_RETRY,
            )
            timeout = timedelta(seconds=int(cases["timeout_s"])) + ATTEMPT_MARGIN
            for case in cases["runs"]:
                found: dict[str, Any] = await workflow.execute_activity(
                    CONTRACT_CASE_ACTIVITY,
                    ContractCaseInput(inp.tool_id, inp.version, case, tenants[case["fixture"]]),
                    result_type=dict,
                    start_to_close_timeout=timeout,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=ATTEMPT_RETRY,
                )
                reports.append(found)
        passed: bool = await workflow.execute_activity(
            CONTRACT_RECORD_ACTIVITY,
            ContractRecordInput(inp.tool_id, inp.version, reports),
            task_queue=CONTROL_TASK_QUEUE,
            result_type=bool,
            start_to_close_timeout=PREPARE_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        return passed


WORKFLOWS = [ToolRunWorkflow, ScheduledToolRunWorkflow, ContractTestWorkflow]
RESULTS_WORKFLOWS = [ProposalDecisionWorkflow, InsightPinWorkflow]  # queue ``results``
