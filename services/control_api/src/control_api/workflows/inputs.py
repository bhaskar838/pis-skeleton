"""Workflow / activity payloads. Plain dataclasses: safe to import inside the Temporal workflow sandbox."""

from __future__ import annotations

from dataclasses import dataclass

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
