"""control-worker: provisioning, tenant upgrades, audit and toolkit assessments (``AssessmentWorkflow``, which reads
the tenant's DRP) on task queue ``control``; dataset registration and profiles (``registry.register_batch``,
``registry.profile_batch``) on queue ``registry``, because only this worker holds tenant DB credentials."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.common import WorkflowIDReusePolicy
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError
from temporalio.worker import Worker

from control_api import schedules, source_schedules
from control_api.bridge import BridgeActivities
from control_api.config import ConfigRegistry
from control_api.contract_tests import ContractTestActivities
from control_api.db import Database
from control_api.drive_files import DriveFileActivities
from control_api.infra.keycloak import IdpAdmin, KeycloakAdmin, NoopIdpAdmin
from control_api.infra.objectstore import ObjectStoreConfig, TenantObjectStore, build_client
from control_api.keys import build_key_service
from control_api.mailer import SmtpMailer
from control_api.quota import QuotaActivities
from control_api.realtime import RedisPublisher
from control_api.reauth import ReauthActivities, ensure
from control_api.registry import RegistryActivities
from control_api.run_files import RunFileActivities
from control_api.settings import ControlSettings, get_settings
from control_api.temporal import connect
from control_api.toolkit import AssessmentActivities, ClientStarter
from control_api.workflows.activities import ProvisioningActivities
from control_api.workflows.definitions import WORKFLOWS
from control_api.workflows.inputs import (
    AUDIT_VERIFY_SCHEDULE_ID,
    AUDIT_VERIFY_WORKFLOW,
    BRIDGE_SWEEP_SCHEDULE_ID,
    BRIDGE_SWEEP_WORKFLOW,
    BRIDGE_SWEEP_WORKFLOW_ID,
    FRESHNESS_SCHEDULE_ID,
    FRESHNESS_WORKFLOW,
    FRESHNESS_WORKFLOW_ID,
    RUN_FILES_SCHEDULE_ID,
    RUN_FILES_WORKFLOW,
    RUN_FILES_WORKFLOW_ID,
    TENANT_MIGRATE_WORKFLOW,
)
from dcs_cbm import CBM_VERSION
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from dcs_contracts.workflows import REGISTRY_TASK_QUEUE
from dcs_vault import Vault

log = logging.getLogger(__name__)


def build_activities(settings: ControlSettings) -> ProvisioningActivities:
    idp: IdpAdmin = (
        KeycloakAdmin(
            settings.keycloak_base_url,
            settings.keycloak_realm,
            settings.keycloak_admin_client_id,
            settings.keycloak_admin_client_secret.get_secret_value(),
        )
        if settings.keycloak_admin_enabled
        else NoopIdpAdmin()
    )
    s3 = build_client(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.aws_region,
    )
    db = Database(settings.control_db_url.get_secret_value(), pool_size=5)
    vault = Vault(build_key_service(settings))
    config = ConfigRegistry(db, settings, lambda: vault)
    return ProvisioningActivities(
        settings=settings,
        db=db,
        vault=vault,
        store=TenantObjectStore(
            s3, ObjectStoreConfig(settings.s3_bucket, settings.s3_sse, settings.object_lock_mode)
        ),
        idp=idp,
        publisher=RedisPublisher(settings.redis_url),
        mailer=SmtpMailer(config),
        config=config,
    )


def build_registry(settings: ControlSettings, acts: ProvisioningActivities) -> RegistryActivities:
    s3 = build_client(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.aws_region,
    )
    return RegistryActivities(settings, s3, acts.role_password, acts.publisher, acts.config)


async def ensure_schedules(client: Client, settings: ControlSettings) -> None:
    """Nightly audit-chain verification at 02:00 UTC (SPEC §8.5)."""
    try:
        await client.create_schedule(
            AUDIT_VERIFY_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    AUDIT_VERIFY_WORKFLOW,
                    id="wf:audit-verify:platform:nightly",
                    task_queue=settings.temporal_task_queue,
                ),
                spec=ScheduleSpec(cron_expressions=["0 2 * * *"]),
            ),
        )
        log.info("created schedule", extra={"schedule": AUDIT_VERIFY_SCHEDULE_ID})
    except ScheduleAlreadyRunningError:
        pass  # every start after the first: the schedule is kept by Temporal
    except RPCError as exc:
        if "already" not in str(exc).lower():
            raise


FRESHNESS_EVERY = timedelta(minutes=15)


async def ensure_freshness_schedule(client: Client, settings: ControlSettings) -> None:
    """The API sources' freshness sweep every quarter of an hour (ADR-0125), created once; Temporal keeps it."""
    try:
        await client.create_schedule(
            FRESHNESS_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    FRESHNESS_WORKFLOW, id=FRESHNESS_WORKFLOW_ID, task_queue=settings.temporal_task_queue
                ),
                spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=FRESHNESS_EVERY)]),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        log.info("created schedule", extra={"schedule": FRESHNESS_SCHEDULE_ID})
    except ScheduleAlreadyRunningError:
        pass


async def ensure_run_files_schedule(client: Client, settings: ControlSettings) -> None:
    """Run-file retention daily at 03:30 UTC (P4-Q8, ADR-0151), created once; Temporal keeps it."""
    try:
        await client.create_schedule(
            RUN_FILES_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    RUN_FILES_WORKFLOW, id=RUN_FILES_WORKFLOW_ID, task_queue=settings.temporal_task_queue
                ),
                spec=ScheduleSpec(cron_expressions=["30 3 * * *"]),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        log.info("created schedule", extra={"schedule": RUN_FILES_SCHEDULE_ID})
    except ScheduleAlreadyRunningError:
        pass


BRIDGE_SWEEP_EVERY = timedelta(minutes=1)


async def ensure_bridge_schedule(client: Client, settings: ControlSettings) -> None:
    """The Bridge's sweep every minute (ADR-0158), created once; Temporal keeps it."""
    try:
        await client.create_schedule(
            BRIDGE_SWEEP_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    BRIDGE_SWEEP_WORKFLOW,
                    id=BRIDGE_SWEEP_WORKFLOW_ID,
                    task_queue=settings.temporal_task_queue,
                ),
                spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=BRIDGE_SWEEP_EVERY)]),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        log.info("created schedule", extra={"schedule": BRIDGE_SWEEP_SCHEDULE_ID})
    except ScheduleAlreadyRunningError:
        pass


def tenant_migrate_workflow_id(version: str = CBM_VERSION) -> str:
    return f"wf:tenant-migrate:platform:cbm-{version}"


async def ensure_tenant_migrations(client: Client, settings: ControlSettings) -> None:
    """Start the rollout of the current tenant schema version once (SPEC §12).

    One workflow ID per version: a completed rollout is not repeated, a failed one is started again by the next
    worker start (after the fix is deployed). New tenants are provisioned at the current version anyway.
    """
    try:
        await client.start_workflow(
            TENANT_MIGRATE_WORKFLOW,
            id=tenant_migrate_workflow_id(),
            task_queue=settings.temporal_task_queue,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        )
        log.info("started tenant schema rollout", extra={"cbm_version": CBM_VERSION})
    except WorkflowAlreadyStartedError:
        pass  # running, or this version is already rolled out


async def ensure_tool_schedules(client: Client) -> None:
    """Every organisation's tool schedules made to match its toolkit at each start (ADR-0103): a change whose sync
    could not be asked for (Temporal out of reach just then) is caught up here."""
    await schedules.ask(ClientStarter(client))


async def ensure_source_schedules(client: Client) -> None:
    """Every organisation's source schedules made to match its sources at each start (ADR-0125), as for tools."""
    await source_schedules.ask(ClientStarter(client))


async def ensure_token_workflows(client: Client, db: Database) -> None:
    """Every OAuth source's ``TokenWorkflow`` running (ADR-0123): one that ended, or a sign-in whose signal could not
    be sent (Temporal out of reach just then), is kept again here."""
    asked = await ensure(db, ClientStarter(client))
    log.info("token workflows ensured", extra={"sources": asked})


async def main() -> None:
    settings = get_settings()
    configure_logging("control-worker", settings.log_level)
    setup_telemetry(settings, "control-worker")
    client = await connect(settings)
    await ensure_schedules(client, settings)
    await ensure_tenant_migrations(client, settings)
    await ensure_freshness_schedule(client, settings)
    await ensure_run_files_schedule(client, settings)
    await ensure_bridge_schedule(client, settings)
    acts = build_activities(settings)
    assessment = AssessmentActivities(settings, acts.db, acts.vault, acts.publisher, acts.config)
    tool_schedules = schedules.ScheduleActivities(settings, acts.db)
    if acts.config is None:  # build_activities always gives the panel
        raise RuntimeError("the control worker needs the panel")
    minutes = QuotaActivities(settings, acts.db, acts.config, acts.publisher, acts.mailer)
    contract = ContractTestActivities(settings, acts.db)  # the contract test's fixtures and report (ADR-0111)
    reauth = ReauthActivities(acts.db, acts.publisher, acts.mailer)  # OAuth sources refused (ADR-0123)
    drives = DriveFileActivities(settings, acts.db)  # a drive's fetched files made uploads (ADR-0147)
    # API sources' schedules, each firing's run and the freshness sweep (ADR-0125)
    source_acts = source_schedules.SourceScheduleActivities(acts.db, acts.config, acts.publisher, acts.mailer)
    bridge = BridgeActivities(
        acts.db, acts.config, acts.publisher, acts.mailer
    )  # the Bridge's sweep (ADR-0158)
    run_files = RunFileActivities(acts.db, acts.config, acts.store)  # run-file retention (ADR-0151)
    worker = Worker(
        client,
        task_queue=settings.temporal_task_queue,
        workflows=WORKFLOWS,
        activities=acts.all()
        + assessment.all()
        + tool_schedules.all()
        + minutes.all()
        + contract.all()
        + reauth.all()
        + drives.all()
        + source_acts.all()
        + run_files.all()
        + bridge.all(),
        interceptors=[TracingInterceptor()],
    )
    registry = Worker(
        client,
        task_queue=REGISTRY_TASK_QUEUE,
        activities=build_registry(settings, acts).all(),
        interceptors=[TracingInterceptor()],
    )
    await ensure_tool_schedules(client)
    await ensure_source_schedules(client)
    await ensure_token_workflows(client, acts.db)
    log.info(
        "control-worker started", extra={"task_queues": [settings.temporal_task_queue, REGISTRY_TASK_QUEUE]}
    )
    await asyncio.gather(worker.run(), registry.run())


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
