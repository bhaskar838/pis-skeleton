"""Run tenant migrations programmatically (used by ProvisionTenantWorkflow and TenantMigrateWorkflow)."""

from __future__ import annotations

from importlib import resources

from alembic import command
from alembic.config import Config

# The tenant schema version recorded in tenant_db.cbm_version, per head revision. Add a line with every tenant
# migration: the control worker upgrades every tenant whose recorded version differs (TenantMigrateWorkflow), and a
# unit test fails when the newest revision has no line. "1.0" once all CBM v1 entities exist (P2-T2b).
SCHEMA_VERSIONS: dict[str, str] = {
    "0001": "0.0",  # Phase 0 baseline
    "0002": "0.1",  # raw registry
    "0003": "0.2",  # documents store
    "0004": "0.3",  # first CBM entities: core, core_quarantine, engine_api_v1 (ADR-0041)
    "0005": "0.4",  # mapping specs, TPS versions, DSL helpers (ADR-0043, ADR-0044)
    "0006": "0.5",  # the worker role may create temporary tables (transform stage, ADR-0046)
    "0007": "0.6",  # column signatures and inclusion dependencies (ADR-0054)
    "0008": "0.7",  # CBM v1: the entities of all eleven domains (ADR-0057)
    "0009": "0.8",  # spec versions keep their dry run and whether they may be accepted without review (ADR-0062)
    "0010": "0.9",  # the DSL helpers of parse_datetime, excel_serial_to_date, gstin_norm and sum_cols (ADR-0064)
    "0011": "0.10",  # core.pii_vault: the values behind employee pseudonyms, insert-only for workers (ADR-0069)
    "0012": "0.11",  # drp.snapshot: Data Readiness Profile v1 documents, append-only (ADR-0070)
    "0013": "0.12",  # mapping.dry_run_preview: live dry-run rows for the person who asked, for an hour (ADR-0073)
    "0014": "0.13",  # results: tool runs, insights, artifacts, action proposals and decisions (ADR-0087)
    "0015": "0.14",  # results.tool_run_log: a run's log lines, per attempt (ADR-0102)
    "0016": "0.15",  # results.insight_pin: insights pinned for the organisation (ADR-0107)
    "0017": "0.16",  # mapping_spec.carried_from: a stream's later batches keep its mapping (ADR-0120)
    "0018": "0.17",  # search_performance_daily and cost_centre (ADR-0165)
}
HEAD_REVISION = max(SCHEMA_VERSIONS)
CBM_VERSION = SCHEMA_VERSIONS[HEAD_REVISION]

TENANT_SCHEMAS: tuple[str, ...] = (
    "raw_registry",
    "mapping",
    "core",
    "core_quarantine",
    "dq",
    "graph",
    "events",
    "drp",
    "engine_api_v1",
    "results",
    "documents",
    "audit_local",
)


def alembic_config(sync_dsn: str) -> Config:
    """``sync_dsn`` is a SQLAlchemy URL using the psycopg driver, connecting as the tenant ``_owner`` role."""
    cfg = Config()
    cfg.set_main_option("script_location", str(resources.files("dcs_cbm") / "migrations"))
    cfg.attributes["sqlalchemy_url"] = sync_dsn
    return cfg


def upgrade_tenant(sync_dsn: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(sync_dsn), revision)


def downgrade_tenant(sync_dsn: str, revision: str) -> None:
    command.downgrade(alembic_config(sync_dsn), revision)
