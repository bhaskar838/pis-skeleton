"""Workflow definitions on a real Temporal test server (time-skipping), with stub activities.

Checks step order, that a failing step triggers ``provision.mark_failed``, and the deprovision sequence.
"""

from __future__ import annotations

import uuid

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from control_api.workflows.definitions import ASSESS_ROUNDS, DEPROVISION_STEPS, PROVISION_STEPS, WORKFLOWS
from control_api.workflows.inputs import (
    AUDIT_VERIFY_WORKFLOW,
    DEPROVISION_WORKFLOW,
    PROVISION_WORKFLOW,
    TENANT_MIGRATE_WORKFLOW,
    AuditVerifyResult,
    DeprovisionInput,
    FailureInput,
    MigrateReport,
    MigrationPlan,
    ProvisionInput,
    StepResult,
    TenantToMigrate,
)
from dcs_contracts.workflows import (
    ASSESS_ACTIVITY,
    ASSESS_ALL_ACTIVITY,
    ASSESS_ALL_WORKFLOW,
    ASSESSMENT_WORKFLOW,
    REASSESS_SIGNAL,
    AssessAllInput,
    AssessInput,
    AssessmentInput,
    AssessmentResult,
)

pytestmark = pytest.mark.integration


def stub_activities(calls: list[str], fail_on: str | None = None) -> list[object]:
    def make(name: str) -> object:
        @activity.defn(name=name)
        async def _act(inp: ProvisionInput | DeprovisionInput) -> StepResult:
            calls.append(name)
            if name == fail_on:
                raise ValueError(f"{name} exploded")  # ValueError is non-retryable in RETRY
            return StepResult(name.split(".", 1)[1])

        return _act

    @activity.defn(name="provision.mark_failed")
    async def mark_failed(inp: FailureInput) -> StepResult:
        calls.append(f"mark_failed:{inp.tenant_id}")
        return StepResult("failed")

    @activity.defn(name="audit.verify_all")
    async def verify_all() -> AuditVerifyResult:
        calls.append("audit.verify_all")
        return AuditVerifyResult(chains=3, failing=0)

    names = [n for n, _ in PROVISION_STEPS] + [n for n, _ in DEPROVISION_STEPS]
    return [make(n) for n in names] + [mark_failed, verify_all]


@pytest.fixture(scope="module")
async def env() -> WorkflowEnvironment:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment  # type: ignore[misc]
    await environment.shutdown()


async def _run(
    env: WorkflowEnvironment, calls: list[str], workflow: str, arg: object, fail_on: str | None = None
):  # type: ignore[no-untyped-def]
    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with Worker(
        env.client, task_queue=queue, workflows=WORKFLOWS, activities=stub_activities(calls, fail_on)
    ):
        return await env.client.execute_workflow(workflow, arg, id=f"wf-{uuid.uuid4().hex}", task_queue=queue)


async def test_provision_runs_steps_in_order(env: WorkflowEnvironment) -> None:
    calls: list[str] = []
    result = await _run(env, calls, PROVISION_WORKFLOW, ProvisionInput("o", "t_abcdefghij", "u"))
    assert calls == [n for n, _ in PROVISION_STEPS]
    assert result == [
        "create_idp_group",
        "create_tenant_key",
        "create_tenant_database",
        "run_tenant_migrations",
        "create_object_prefixes",
        "finalize",
    ]


async def test_provision_failure_marks_failed(env: WorkflowEnvironment) -> None:
    calls: list[str] = []
    with pytest.raises(WorkflowFailureError):
        await _run(
            env,
            calls,
            PROVISION_WORKFLOW,
            ProvisionInput("o", "t_abcdefghij", "u"),
            fail_on="provision.create_tenant_database",
        )
    assert calls == [
        "provision.create_idp_group",
        "provision.create_tenant_key",
        "provision.create_tenant_database",
        "mark_failed:t_abcdefghij",
    ]


async def test_deprovision_sequence(env: WorkflowEnvironment) -> None:
    calls: list[str] = []
    await _run(env, calls, DEPROVISION_WORKFLOW, DeprovisionInput("o", "t_abcdefghij", "staff", "test", 7))
    assert calls == [n for n, _ in DEPROVISION_STEPS]


async def test_audit_verify_workflow(env: WorkflowEnvironment) -> None:
    calls: list[str] = []
    result = await _run(env, calls, AUDIT_VERIFY_WORKFLOW, None)
    assert calls == ["audit.verify_all"]
    assert result == {"chains": 3, "failing": 0}  # untyped start by name returns the JSON payload


# ------------------------------------------------------------------------- tenant schema rollout (P1-T11a)
def tenants(*ids: str) -> list[TenantToMigrate]:
    return [TenantToMigrate(f"org-{i}", i, "0.0") for i in ids]


async def _rollout(
    env: WorkflowEnvironment, plan: MigrationPlan, broken: set[str]
) -> tuple[list[str], object]:
    calls: list[str] = []

    @activity.defn(name="tenant.migrations_due")
    async def due() -> MigrationPlan:
        calls.append("due")
        return plan

    @activity.defn(name="tenant.migrate")
    async def migrate(t: TenantToMigrate) -> StepResult:
        calls.append(t.tenant_id)
        if t.tenant_id in broken:
            raise ValueError("migration failed")  # non-retryable in RETRY: one attempt per tenant
        return StepResult("migrated", plan.target)

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[due, migrate]):
        try:
            result: object = await env.client.execute_workflow(
                TENANT_MIGRATE_WORKFLOW,
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=MigrateReport,
            )
        except WorkflowFailureError as err:
            result = err
    return calls, result


async def test_rollout_upgrades_the_canary_then_the_rest(env: WorkflowEnvironment) -> None:
    calls, result = await _rollout(env, MigrationPlan("0.1", tenants("a"), tenants("b", "c")), set())
    assert calls == ["due", "a", "b", "c"]
    assert result == MigrateReport("0.1", 3)


async def test_a_failing_canary_stops_the_rollout(env: WorkflowEnvironment) -> None:
    calls, result = await _rollout(env, MigrationPlan("0.1", tenants("a", "b"), tenants("c")), {"a"})
    assert calls == ["due", "a", "b"]  # the canary wave finishes, the rest never starts
    assert isinstance(result, WorkflowFailureError)
    assert "canary: 1 tenant(s) failed to migrate to 0.1 (a)" in str(result.cause)


async def test_a_failure_in_the_rollout_wave_still_upgrades_the_others(env: WorkflowEnvironment) -> None:
    calls, result = await _rollout(env, MigrationPlan("0.1", tenants("a"), tenants("b", "c")), {"b"})
    assert calls == ["due", "a", "b", "c"]
    assert isinstance(result, WorkflowFailureError) and "rollout: 1 tenant(s)" in str(result.cause)


async def test_nothing_to_upgrade(env: WorkflowEnvironment) -> None:
    calls, result = await _rollout(env, MigrationPlan("0.1", [], []), set())
    assert calls == ["due"] and result == MigrateReport("0.1", 0)


# ---------------------------------------------------------------- the assessment (P3-T5b1, ADR-0092)


async def _assessments(
    env: WorkflowEnvironment, signal: str | None, asks: dict[int, list[str]]
) -> tuple[list[list[str]], AssessmentResult, bool]:
    """Runs AssessmentWorkflow, started with ``signal`` (or none), against a stub activity that, on its n-th call,
    asks again with each reason in ``asks[n]`` while it runs. The reasons each call got, the result, and whether the
    workflow continued as new."""
    queue = f"q-{uuid.uuid4().hex[:8]}"
    wf_id = f"wf:assessment:t_{uuid.uuid4().hex[:10]}:toolkit"
    seen: list[list[str]] = []

    @activity.defn(name=ASSESS_ACTIVITY)
    async def assess(inp: AssessInput) -> AssessmentResult:
        seen.append(list(inp.reasons))
        for reason in asks.get(len(seen), []):
            await env.client.get_workflow_handle(wf_id).signal(REASSESS_SIGNAL, reason)
        return AssessmentResult(len(seen), len(seen) == 1)

    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[assess]):
        handle = await env.client.start_workflow(
            ASSESSMENT_WORKFLOW,
            AssessmentInput("o", "t_abcdefghij"),
            id=wf_id,
            task_queue=queue,
            start_signal=REASSESS_SIGNAL if signal else None,
            start_signal_args=[signal] if signal else [],
            result_type=AssessmentResult,
        )
        first_run = handle.result_run_id
        result = await handle.result()
        latest = await env.client.get_workflow_handle(wf_id).describe()
    return seen, result, latest.run_id != first_run


async def test_an_assessment_runs_once_per_request(env: WorkflowEnvironment) -> None:
    assert await _assessments(env, "person", {}) == ([["person"]], AssessmentResult(1, True), False)
    assert await _assessments(env, None, {}) == ([[]], AssessmentResult(1, True), False)


async def test_requests_during_an_assessment_make_it_run_once_more(env: WorkflowEnvironment) -> None:
    seen, result, continued = await _assessments(env, "person", {1: ["drp", "tools"]})
    assert seen == [["person"], ["drp", "tools"]]
    assert result == AssessmentResult(2, False) and not continued


async def test_a_long_run_of_requests_continues_as_new_with_what_was_asked(env: WorkflowEnvironment) -> None:
    asks = {n: ["drp"] for n in range(1, ASSESS_ROUNDS + 2)}
    seen, result, continued = await _assessments(env, "person", asks)
    # every round asks again: after ASSESS_ROUNDS the run continues as new, and the next one starts with the reason
    # the last round was asked for, assesses it, is asked once more and stops
    assert continued and len(seen) == ASSESS_ROUNDS + 2
    assert seen == [["person"]] + [["drp"]] * (ASSESS_ROUNDS + 1)
    assert result == AssessmentResult(ASSESS_ROUNDS + 2, False)


async def test_everyone_is_asked_for_once_per_round_with_the_reasons_given(env: WorkflowEnvironment) -> None:
    """P3-T5b2: AssessAllWorkflow passes on each round's reasons once, however often each was given."""
    queue = f"q-{uuid.uuid4().hex[:8]}"
    wf_id = f"wf:assessment:all:{uuid.uuid4().hex[:10]}"
    seen: list[list[str]] = []

    @activity.defn(name=ASSESS_ALL_ACTIVITY)
    async def ask_everyone(inp: AssessAllInput) -> int:
        seen.append(list(inp.reasons))
        if len(seen) == 1:  # three requests while the first round runs: one more round
            for reason in ("tools", "settings", "tools"):
                await env.client.get_workflow_handle(wf_id).signal(REASSESS_SIGNAL, reason)
        return 3

    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[ask_everyone]):
        handle = await env.client.start_workflow(
            ASSESS_ALL_WORKFLOW,
            AssessAllInput(),
            id=wf_id,
            task_queue=queue,
            start_signal=REASSESS_SIGNAL,
            start_signal_args=["tools"],
            result_type=int,
        )
        assert await handle.result() == 3
    assert seen == [["tools"], ["settings", "tools"]]
