"""Workflow definitions. Activities are referenced by name, so this module stays sandbox-safe."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    ChildWorkflowError,
    WorkflowAlreadyStartedError,
)

with workflow.unsafe.imports_passed_through():
    from control_api.workflows.inputs import (
        AUDIT_VERIFY_WORKFLOW,
        BRIDGE_SWEEP_ACTIVITY,
        BRIDGE_SWEEP_WORKFLOW,
        DEPROVISION_WORKFLOW,
        END_SCHEDULED_SYNC_ACTIVITY,
        FRESHNESS_ACTIVITY,
        FRESHNESS_WORKFLOW,
        PROVISION_WORKFLOW,
        RUN_FILES_ACTIVITY,
        RUN_FILES_WORKFLOW,
        SCHEDULED_SYNC_ACTIVITY,
        SCHEDULED_SYNC_WORKFLOW,
        SOURCE_SCHEDULES_SIGNAL,
        SOURCE_SCHEDULES_WORKFLOW,
        SYNC_SOURCE_SCHEDULES_ACTIVITY,
        TENANT_MIGRATE_WORKFLOW,
        AuditVerifyResult,
        BridgeSwept,
        DeprovisionInput,
        EndScheduledSyncInput,
        FailureInput,
        FreshnessResult,
        MigrateReport,
        MigrationPlan,
        ProvisionInput,
        ScheduledSync,
        ScheduledSyncInput,
        SourceSchedulesInput,
        StepResult,
        TenantToMigrate,
    )
    from dcs_contracts.workflows import (
        ACQUIRE_TASK_QUEUE,
        ASSESS_ACTIVITY,
        ASSESS_ALL_ACTIVITY,
        ASSESS_ALL_WORKFLOW,
        ASSESSMENT_WORKFLOW,
        DROP_INBOX_ACTIVITY,
        REASSESS_SIGNAL,
        SYNC_SCHEDULES_ACTIVITY,
        SYNC_SCHEDULES_SIGNAL,
        SYNC_SOURCE_WORKFLOW,
        TOOL_SCHEDULES_WORKFLOW,
        WEBHOOK_SIGNAL,
        WEBHOOK_TRIGGER,
        WEBHOOK_WORKFLOW,
        AssessAllInput,
        AssessInput,
        AssessmentInput,
        AssessmentResult,
        DropInboxInput,
        SyncSourceInput,
        ToolSchedulesInput,
        WebhookInput,
        sync_workflow_id,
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


@workflow.defn(name=SOURCE_SCHEDULES_WORKFLOW)
class SourceSchedulesWorkflow:
    """One per tenant (``wf:source-schedules:<tenant>:sources``) and one for all (``wf:source-schedules:all:sources``)
    (P4-T6a, ADR-0125): makes the sources' Temporal Schedules match their sources, again while requests came in during
    the last round, as ``ToolSchedulesWorkflow`` does for tools."""

    def __init__(self) -> None:
        self.asked = False

    @workflow.signal(name=SOURCE_SCHEDULES_SIGNAL)
    def sync(self, _reason: str) -> None:
        self.asked = True

    @workflow.run
    async def run(self, inp: SourceSchedulesInput) -> int:
        checked, rounds = 0, 0
        while self.asked or rounds == 0:
            self.asked = False
            checked = await workflow.execute_activity(
                SYNC_SOURCE_SCHEDULES_ACTIVITY,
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


SCHEDULED_SYNC_TIMEOUT = timedelta(minutes=1)
SCHEDULED_SYNC_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=20),
    maximum_attempts=5,
    non_retryable_error_types=["SourceSchedulesRefused"],
)


@workflow.defn(name=SCHEDULED_SYNC_WORKFLOW)
class ScheduledSyncWorkflow:
    """A firing of a source's schedule (P4-T6a, ADR-0125): a queued run where the source may sync now, then its sync as
    a child under the source's one sync ID, waited for so the schedule (overlap ``SKIP``) never overlaps its own sync.
    A sync someone started meanwhile holds the ID: the run ends ``cancelled`` (``sync_running``). Returns what the
    firing came to: ``synced``, ``partial``, ``failed`` or why it synced nothing. A webhook micro-batch (ADR-0127) is
    one too, with its inbox keys."""

    @workflow.run
    async def run(self, inp: ScheduledSyncInput) -> str:
        found: ScheduledSync = await workflow.execute_activity(
            SCHEDULED_SYNC_ACTIVITY,
            inp,
            result_type=ScheduledSync,
            start_to_close_timeout=SCHEDULED_SYNC_TIMEOUT,
            retry_policy=SCHEDULED_SYNC_RETRY,
        )
        if not found.sync_run_id:
            return found.reason or "declined"
        try:
            child = await workflow.start_child_workflow(
                SYNC_SOURCE_WORKFLOW,
                SyncSourceInput(
                    inp.org_id, inp.tenant_id, inp.source_id, found.sync_run_id, inbox=list(inp.inbox)
                ),
                id=sync_workflow_id(inp.tenant_id, inp.source_id),
                task_queue=ACQUIRE_TASK_QUEUE,
                parent_close_policy=workflow.ParentClosePolicy.ABANDON,  # a sync once started ends on its own terms
            )
        except WorkflowAlreadyStartedError:
            await workflow.execute_activity(
                END_SCHEDULED_SYNC_ACTIVITY,
                EndScheduledSyncInput(inp.org_id, inp.tenant_id, found.sync_run_id, "sync_running"),
                result_type=bool,
                start_to_close_timeout=SCHEDULED_SYNC_TIMEOUT,
                retry_policy=SCHEDULED_SYNC_RETRY,
            )
            return "sync_running"
        try:
            result = await child
        except ChildWorkflowError:
            return "failed"  # the run says why
        outcome = result.get("outcome") if isinstance(result, dict) else None
        return outcome if outcome in ("partial", "failed") else "synced"


WEBHOOK_TRIES = 3  # syncs that may fail a hook before it is dropped
WEBHOOK_FIRST = timedelta(minutes=1)  # how long a start waits for its first hook
WEBHOOK_BUSY_MAX = timedelta(minutes=15)  # the longest wait for another sync of the source to end
WEBHOOK_ROUNDS = 100  # rounds before continue-as-new
DROP_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=1))
DROPPED = ("synced",)  # a hook synced is done with
RETRIED = ("partial", "failed")  # a hook a sync failed is tried again, up to WEBHOOK_TRIES
# another sync of the source holds its ID, or the organisation's syncs are at the panel's cap: the hooks wait, untouched
WAITING = ("sync_running", "org_busy")


@workflow.defn(name=WEBHOOK_WORKFLOW)
class WebhookWorkflow:
    """A source's webhooks (P4-T6c, ADR-0127), one per source (``wf:webhook:<tenant>:<source>``), started or signalled
    by control-api with each hook's inbox key. The first pending hook waits ``batch_seconds`` for others; then the
    batch syncs as ``ScheduledSyncWorkflow`` with trigger ``webhook``, by the same rules as a schedule's firing. Hooks
    a source cannot sync now (paused, deleted, waiting for a sign-in ...) are dropped: its schedule reads what they
    said. Ends when nothing is pending; the next hook starts it again."""

    def __init__(self) -> None:
        self.pending: dict[str, int] = {}

    @workflow.signal(name=WEBHOOK_SIGNAL)
    def event(self, key: str) -> None:
        self.pending.setdefault(key, 0)

    @workflow.run
    async def run(self, inp: WebhookInput) -> int:
        for key, tries in inp.pending.items():
            self.pending.setdefault(key, tries)
        try:  # the starting hook's signal comes with the start; a start without one waits a moment, then ends
            await workflow.wait_condition(lambda: bool(self.pending), timeout=WEBHOOK_FIRST)
        except TimeoutError:
            return 0
        synced, rounds = 0, 0
        wait = timedelta(seconds=inp.batch_seconds)
        while self.pending:
            await workflow.sleep(wait)
            batch, self.pending = self.pending, {}
            outcome: str = await workflow.execute_child_workflow(
                SCHEDULED_SYNC_WORKFLOW,
                ScheduledSyncInput(
                    inp.org_id, inp.tenant_id, inp.source_id, trigger=WEBHOOK_TRIGGER, inbox=sorted(batch)
                ),
                id=f"{workflow.info().workflow_id}:{workflow.info().run_id}:{rounds}",
                result_type=str,
            )
            rounds += 1
            if outcome in WAITING:
                for key, tries in batch.items():
                    self.pending.setdefault(key, tries)
                wait = min(wait * 2, WEBHOOK_BUSY_MAX)
                continue
            wait = timedelta(seconds=inp.batch_seconds)
            done = list(batch)
            if outcome in DROPPED:
                synced += len(batch)
            elif outcome in RETRIED:
                done = [key for key, tries in batch.items() if tries + 1 >= WEBHOOK_TRIES]
                for key, tries in batch.items():
                    if tries + 1 < WEBHOOK_TRIES:
                        self.pending.setdefault(key, tries + 1)
            await self._drop(inp, done)
            if self.pending and rounds >= WEBHOOK_ROUNDS:
                workflow.continue_as_new(
                    WebhookInput(
                        inp.org_id, inp.tenant_id, inp.source_id, inp.batch_seconds, dict(self.pending)
                    )
                )
        return synced

    async def _drop(self, inp: WebhookInput, keys: list[str]) -> None:
        """The hooks' inbox objects deleted by the acquire worker; one it cannot delete is left to the staging
        prefix's lifecycle rule, never retried here for ever."""
        if not keys:
            return
        try:
            await workflow.execute_activity(
                DROP_INBOX_ACTIVITY,
                DropInboxInput(inp.tenant_id, inp.source_id, sorted(keys)),
                task_queue=ACQUIRE_TASK_QUEUE,
                result_type=int,
                start_to_close_timeout=timedelta(minutes=2),
                schedule_to_close_timeout=timedelta(minutes=30),
                retry_policy=DROP_RETRY,
            )
        except ActivityError as exc:
            workflow.logger.warning("webhooks not dropped", extra={"cause": type(exc.cause).__name__})


FRESHNESS_TIMEOUT = timedelta(minutes=10)


@workflow.defn(name=FRESHNESS_WORKFLOW)
class SourceFreshnessWorkflow:
    """The freshness sweep (P4-T6a, ADR-0125), started by a Temporal Schedule every quarter of an hour."""

    @workflow.run
    async def run(self, _: None = None) -> FreshnessResult:
        result: FreshnessResult = await workflow.execute_activity(
            FRESHNESS_ACTIVITY,
            result_type=FreshnessResult,
            start_to_close_timeout=FRESHNESS_TIMEOUT,
            heartbeat_timeout=SYNC_HEARTBEAT,
            retry_policy=RETRY,
        )
        return result


BRIDGE_SWEEP_TIMEOUT = timedelta(minutes=2)


@workflow.defn(name=BRIDGE_SWEEP_WORKFLOW)
class BridgeSweepWorkflow:
    """The Bridge's sweep (P5-T3b, ADR-0158), started by a Temporal Schedule every minute."""

    @workflow.run
    async def run(self, _: None = None) -> BridgeSwept:
        swept: BridgeSwept = await workflow.execute_activity(
            BRIDGE_SWEEP_ACTIVITY,
            result_type=BridgeSwept,
            start_to_close_timeout=BRIDGE_SWEEP_TIMEOUT,
            retry_policy=RETRY,
        )
        return swept


RUN_FILES_TIMEOUT = timedelta(hours=1)


@workflow.defn(name=RUN_FILES_WORKFLOW)
class RunFilesWorkflow:
    """Run-file retention (P4-Q8, ADR-0151), started daily by a Temporal Schedule."""

    @workflow.run
    async def run(self, _: None = None) -> int:
        deleted: int = await workflow.execute_activity(
            RUN_FILES_ACTIVITY,
            result_type=int,
            start_to_close_timeout=RUN_FILES_TIMEOUT,
            heartbeat_timeout=SYNC_HEARTBEAT,
            retry_policy=RETRY,
        )
        return deleted


WORKFLOWS = [
    ProvisionTenantWorkflow,
    DeprovisionTenantWorkflow,
    AuditVerifyWorkflow,
    TenantMigrateWorkflow,
    AssessmentWorkflow,
    AssessAllWorkflow,
    ToolSchedulesWorkflow,
    SourceSchedulesWorkflow,
    ScheduledSyncWorkflow,
    SourceFreshnessWorkflow,
    WebhookWorkflow,
    RunFilesWorkflow,
    BridgeSweepWorkflow,
]
