"""Workflow definitions. Activities are referenced by name, so this module stays sandbox-safe."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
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
        SYNC_SCHEDULES_ACTIVITY,
        SYNC_SCHEDULES_SIGNAL,
        TOOL_SCHEDULES_WORKFLOW,
        AssessAllInput,
        AssessInput,
        AssessmentInput,
        AssessmentResult,
        ToolSchedulesInput,
    )

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=6,
    non_retryable_error_types=["ValueError"],
)


def _opts(minutes: int) -> dict[str, Any]:
    return {"start_to_close_timeout": timedelta(minutes=minutes), "retry_policy": RETRY}


PROVISION_STEPS: tuple[tuple[str, int], ...] = (
    ("provision.create_idp_group", 2),
    ("provision.create_tenant_key", 2),
    ("provision.create_tenant_database", 3),
    ("provision.run_tenant_migrations", 5),
    ("provision.create_object_prefixes", 2),
    ("provision.finalize", 2),
)

DEPROVISION_STEPS: tuple[tuple[str, int], ...] = (
    ("deprovision.delete_idp_group", 2),
    ("deprovision.drop_database", 5),
    ("deprovision.delete_object_prefixes", 10),
    ("deprovision.schedule_key_deletion", 2),
    ("deprovision.finalize", 2),
)


@workflow.defn(name=PROVISION_WORKFLOW)
class ProvisionTenantWorkflow:
    def __init__(self) -> None:
        self.done: list[str] = []

    @workflow.query
    def progress(self) -> list[str]:
        return self.done

    @workflow.run
    async def run(self, inp: ProvisionInput) -> list[str]:
        try:
            for name, minutes in PROVISION_STEPS:
                result = await workflow.execute_activity(name, inp, result_type=StepResult, **_opts(minutes))
                self.done.append(result.step)
        except ActivityError as err:
            cause = err.cause or err
            await workflow.execute_activity(
                "provision.mark_failed",
                FailureInput(inp.org_id, inp.tenant_id, str(cause)),
                result_type=StepResult,
                **_opts(1),
            )
            raise
        return self.done


@workflow.defn(name=DEPROVISION_WORKFLOW)
class DeprovisionTenantWorkflow:
    def __init__(self) -> None:
        self.done: list[str] = []

    @workflow.query
    def progress(self) -> list[str]:
        return self.done

    @workflow.run
    async def run(self, inp: DeprovisionInput) -> list[str]:
        for name, minutes in DEPROVISION_STEPS:
            result = await workflow.execute_activity(name, inp, result_type=StepResult, **_opts(minutes))
            self.done.append(result.step)
        return self.done


@workflow.defn(name=AUDIT_VERIFY_WORKFLOW)
class AuditVerifyWorkflow:
    @workflow.run
    async def run(self, _: None = None) -> AuditVerifyResult:
        result: AuditVerifyResult = await workflow.execute_activity(
            "audit.verify_all", result_type=AuditVerifyResult, **_opts(30)
        )
        return result


@workflow.defn(name=TENANT_MIGRATE_WORKFLOW)
class TenantMigrateWorkflow:
    """Upgrade every tenant DB that is behind the current schema version, canary wave first (SPEC §12).

    A tenant that still fails after its retries stops the rollout at the end of its wave: the canary's failure keeps
    the rest on the old version, and the workflow fails so the failure shows in Temporal. Tenants are upgraded one
    at a time; the migrations are small and this keeps the load on the cluster flat.
    """

    def __init__(self) -> None:
        self.migrated: list[str] = []

    @workflow.query
    def progress(self) -> list[str]:
        return self.migrated

    @workflow.run
    async def run(self, _: None = None) -> MigrateReport:
        plan: MigrationPlan = await workflow.execute_activity(
            "tenant.migrations_due", result_type=MigrationPlan, **_opts(2)
        )
        for wave, tenants in (("canary", plan.canary), ("rollout", plan.rest)):
            failed = [t.tenant_id for t in tenants if not await self._migrate(t)]
            if failed:
                shown = ", ".join(failed[:20])
                raise ApplicationError(
                    f"{wave}: {len(failed)} tenant(s) failed to migrate to {plan.target} ({shown}); rollout stopped",
                    type="TenantMigrationFailed",
                )
        return MigrateReport(plan.target, len(self.migrated))

    async def _migrate(self, tenant: TenantToMigrate) -> bool:
        try:
            await workflow.execute_activity("tenant.migrate", tenant, result_type=StepResult, **_opts(10))
        except ActivityError:
            return False
        self.migrated.append(tenant.tenant_id)
        return True


ASSESS_TIMEOUT = timedelta(minutes=2)
ASSESS_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=8,
    non_retryable_error_types=["AssessmentRefused"],
)
ASSESS_ROUNDS = 50  # then continue as new, so a busy tenant's history stays short


@workflow.defn(name=ASSESSMENT_WORKFLOW)
class AssessmentWorkflow:
    """One per tenant (``wf:assessment:<tenant>:toolkit``, P3-T5b, ADR-0092). Every trigger signals it through
    signal-with-start; it assesses, and assesses again while requests came in during the last round."""

    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.asked = False

    @workflow.signal(name=REASSESS_SIGNAL)
    def reassess(self, reason: str) -> None:
        self.reasons.append(reason)
        self.asked = True

    @workflow.run
    async def run(self, inp: AssessmentInput) -> AssessmentResult | None:
        result: AssessmentResult | None = None
        rounds = 0
        self.reasons[:0] = inp.reasons  # what the run before asked for and did not get to
        while self.asked or rounds == 0:  # started without a signal: one round
            self.asked, reasons, self.reasons = False, self.reasons, []
            result = await workflow.execute_activity(
                ASSESS_ACTIVITY,
                AssessInput(inp.org_id, inp.tenant_id, reasons),
                result_type=AssessmentResult,
                start_to_close_timeout=ASSESS_TIMEOUT,
                retry_policy=ASSESS_RETRY,
            )
            rounds += 1
            if self.asked and rounds >= ASSESS_ROUNDS:
                workflow.continue_as_new(AssessmentInput(inp.org_id, inp.tenant_id, self.reasons))
        return result


ASSESS_ALL_TIMEOUT = timedelta(minutes=30)  # one signal-with-start per active organisation
ASSESS_ALL_HEARTBEAT = timedelta(minutes=1)


@workflow.defn(name=ASSESS_ALL_WORKFLOW)
class AssessAllWorkflow:
    """One for the deployment (``wf:assessment:all:toolkit``, P3-T5b2, ADR-0092 §6): a change that concerns every
    organisation (a tool imported, the panel's assessment settings) signals it, and it asks for each active
    organisation's assessment. Requests during a round make one more round, as for ``AssessmentWorkflow``."""

    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.asked = False

    @workflow.signal(name=REASSESS_SIGNAL)
    def reassess(self, reason: str) -> None:
        self.reasons.append(reason)
        self.asked = True

    @workflow.run
    async def run(self, inp: AssessAllInput) -> int:
        asked = 0
        rounds = 0
        self.reasons[:0] = inp.reasons
        while self.asked or rounds == 0:
            self.asked, reasons, self.reasons = False, self.reasons, []
            asked = await workflow.execute_activity(
                ASSESS_ALL_ACTIVITY,
                AssessAllInput(sorted(set(reasons))),
                result_type=int,
                start_to_close_timeout=ASSESS_ALL_TIMEOUT,
                heartbeat_timeout=ASSESS_ALL_HEARTBEAT,
                retry_policy=ASSESS_RETRY,
            )
            rounds += 1
            if self.asked and rounds >= ASSESS_ROUNDS:
                workflow.continue_as_new(AssessAllInput(self.reasons))
        return asked


SYNC_TIMEOUT = timedelta(minutes=30)  # every organisation's, one schedule after another
SYNC_HEARTBEAT = timedelta(minutes=1)
SYNC_RETRY = RetryPolicy(  # until Temporal's schedules answer: the toolkit says what they must be
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
    non_retryable_error_types=["ToolSchedulesRefused"],
)


@workflow.defn(name=TOOL_SCHEDULES_WORKFLOW)
class ToolSchedulesWorkflow:
    """One per tenant (``wf:tool-schedules:<tenant>:toolkit``) and one for all (``wf:tool-schedules:all:toolkit``)
    (P3-T7d1, ADR-0103): makes the Temporal Schedules match the toolkit, and does it again while requests came in
    during the last round, as ``AssessmentWorkflow`` does."""

    def __init__(self) -> None:
        self.asked = False

    @workflow.signal(name=SYNC_SCHEDULES_SIGNAL)
    def sync(self, _reason: str) -> None:
        self.asked = True

    @workflow.run
    async def run(self, inp: ToolSchedulesInput) -> int:
        checked, rounds = 0, 0
        while self.asked or rounds == 0:
            self.asked = False
            checked = await workflow.execute_activity(
                SYNC_SCHEDULES_ACTIVITY,
                inp,
                result_type=int,
                start_to_close_timeout=SYNC_TIMEOUT,
                heartbeat_timeout=SYNC_HEARTBEAT,
                retry_policy=SYNC_RETRY,
            )
            rounds += 1
            if self.asked and rounds >= ASSESS_ROUNDS:
                workflow.continue_as_new(inp)
        return checked


WORKFLOWS = [
    ProvisionTenantWorkflow,
    DeprovisionTenantWorkflow,
    AuditVerifyWorkflow,
    TenantMigrateWorkflow,
    AssessmentWorkflow,
    AssessAllWorkflow,
    ToolSchedulesWorkflow,
]
