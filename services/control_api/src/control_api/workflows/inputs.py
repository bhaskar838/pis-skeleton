"""Workflow / activity payloads. Plain dataclasses: safe to import inside the Temporal workflow sandbox."""

from __future__ import annotations

from dataclasses import dataclass, field

PROVISION_WORKFLOW = "ProvisionTenantWorkflow"
DEPROVISION_WORKFLOW = "DeprovisionTenantWorkflow"
AUDIT_VERIFY_WORKFLOW = "AuditVerifyWorkflow"
AUDIT_VERIFY_SCHEDULE_ID = "audit-verify-nightly"
TENANT_MIGRATE_WORKFLOW = "TenantMigrateWorkflow"


@dataclass(frozen=True)
class ProvisionInput:
    org_id: str
    tenant_id: str
    requested_by: str  # actor id (user uuid)


@dataclass(frozen=True)
class DeprovisionInput:
    org_id: str
    tenant_id: str
    requested_by: str  # staff subject
    reason: str
    pending_days: int = 30


@dataclass(frozen=True)
class FailureInput:
    org_id: str
    tenant_id: str
    error: str


@dataclass(frozen=True)
class StepResult:
    step: str
    detail: str = ""


@dataclass(frozen=True)
class AuditVerifyResult:
    chains: int
    failing: int


@dataclass(frozen=True)
class TenantToMigrate:
    org_id: str
    tenant_id: str
    from_version: str | None


@dataclass(frozen=True)
class MigrationPlan:
    """Tenants behind ``target``: the canary wave first, then the rest (SPEC §12 "canary-first rollout")."""

    target: str
    canary: list[TenantToMigrate]
    rest: list[TenantToMigrate]


@dataclass(frozen=True)
class MigrateReport:
    target: str
    migrated: int


# Sync schedules and freshness of API sources (P4-T6a, plan D6, ADR-0125), all on queue ``control``. Each API source
# with a schedule has a Temporal Schedule ``sync:<tenant>:<source>`` (an interval, never a cron) that starts
# ``ScheduledSyncWorkflow``: ``sources.scheduled_sync`` makes a queued run where the source may sync now, then the
# workflow starts ``SyncSourceWorkflow`` as a child under the source's one sync ID and waits for it, so a schedule
# never overlaps its own sync; a sync someone started meanwhile ends the run ``cancelled`` (``sync_running``).
# ``SourceSchedulesWorkflow`` makes a tenant's schedules match its sources, or every tenant's; whatever changes one asks
# it by signal-with-start. ``SourceFreshnessWorkflow``, every quarter of an hour, tells a stale source's managers once.
SCHEDULED_SYNC_WORKFLOW = "ScheduledSyncWorkflow"
SCHEDULED_SYNC_ACTIVITY = "sources.scheduled_sync"
END_SCHEDULED_SYNC_ACTIVITY = "sources.end_scheduled_sync"
SOURCE_SCHEDULES_WORKFLOW = "SourceSchedulesWorkflow"
SYNC_SOURCE_SCHEDULES_ACTIVITY = "sources.sync_schedules"
SOURCE_SCHEDULES_SIGNAL = "sync"
SOURCE_SCHEDULES_KEY = "sources"  # the sync workflow's natural key
SOURCE_SCHEDULES_ALL_ID = "wf:source-schedules:all:sources"
FRESHNESS_WORKFLOW = "SourceFreshnessWorkflow"
FRESHNESS_ACTIVITY = "sources.freshness"
FRESHNESS_SCHEDULE_ID = "source-freshness"
FRESHNESS_WORKFLOW_ID = "wf:source-freshness:platform:sweep"

# Run-file retention (P4-Q8, ADR-0151): ``RunFilesWorkflow``, daily, deletes tool-run files older than the panel's
# ``engine_bay.run_file_days`` from every tenant's exports zone; the runs and their figures stay.
RUN_FILES_WORKFLOW = "RunFilesWorkflow"
RUN_FILES_ACTIVITY = "retention.run_files"
RUN_FILES_SCHEDULE_ID = "run-files"
RUN_FILES_WORKFLOW_ID = "wf:run-files:platform:sweep"

# The Bridge's sweep (P5-T3b, ADR-0158): ``BridgeSweepWorkflow``, every minute, moves what the relay did into the audit
# log, tells people about an agent that has been offline for a day and deletes old pairing codes.
BRIDGE_SWEEP_WORKFLOW = "BridgeSweepWorkflow"
BRIDGE_SWEEP_ACTIVITY = "bridge.sweep"
BRIDGE_SWEEP_SCHEDULE_ID = "bridge-sweep"
BRIDGE_SWEEP_WORKFLOW_ID = "wf:bridge-sweep:platform:sweep"


def sync_schedule_id(tenant_id: str, source_id: str) -> str:
    """The Temporal Schedule of one API source."""
    return f"sync:{tenant_id}:{source_id}"


@dataclass(frozen=True)
class ScheduledSyncInput:
    """``trigger``: ``schedule`` (a Schedule's firing) or ``webhook`` (a webhook micro-batch, ADR-0127, whose inbox
    keys are ``inbox``)."""

    org_id: str
    tenant_id: str
    source_id: str
    trigger: str = "schedule"
    inbox: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ScheduledSync:
    """What a firing found: the queued run it made (``sync_run_id``), or why it syncs nothing (``reason``:
    ``org_not_active``, ``source_<status>``, ``no_consent``, ``connector_not_shipped``, ``credential_missing``,
    ``sync_running``)."""

    sync_run_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class EndScheduledSyncInput:
    org_id: str
    tenant_id: str
    sync_run_id: str
    reason: str


@dataclass(frozen=True)
class SourceSchedulesInput:
    """One organisation's sources, or every organisation's when both are empty."""

    org_id: str = ""
    tenant_id: str = ""


@dataclass(frozen=True)
class BridgeSwept:
    """A sweep of the Bridge: events moved into the audit log, agents newly told about as offline."""

    audited: int = 0
    offline: int = 0


@dataclass(frozen=True)
class FreshnessResult:
    """A sweep: sources checked, newly stale (their managers told), fresh again."""

    checked: int = 0
    stale: int = 0
    fresh: int = 0
