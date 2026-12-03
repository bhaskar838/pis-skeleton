# ADR-0018: Raw registry: registration on the control worker, canary-first tenant upgrades
- Status: Accepted (P1-T11a)
- Date: 2026-12-04
- Spec references: §2 P3 ("raw is immutable"), §8.2 (TenantContext), §11.2 (`raw_registry`), §12 ("applied to every
  tenant DB by `TenantMigrateWorkflow` with a canary-first rollout"), §17.1; ADR-0002 (DB per tenant), ADR-0011
  (panel settings), ADR-0013 (parse sandbox), ADR-0017 (Ingestion Manifest v1)

## Context
After a file is parsed and its manifest stored, its datasets must appear in the tenant database
(`raw_registry.ingestion_batch`, `raw_dataset`). Writing there needs the tenant's `rw` role password, which is sealed
with the tenant key. The ingest worker deliberately holds no master key and no tenant DB credentials (it handles
data derived from hostile files). Later channels (API connectors, the Bridge, the browser) will need the same step.

The new tables are also the first tenant migration since the Phase 0 baseline, and the dev stack already has tenants.

## Decision
### 1. Registration is one channel-agnostic activity on the control worker
- `registry.register_batch` (`control_api.registry`) runs on its own task queue, `registry`, served by the control
  worker next to `control`. Any channel's workflow calls it with `(org_id, tenant_id, manifest_key)` after storing
  its manifest (`dcs_contracts.workflows`). Only the control worker opens tenant DB credentials.
- Its inputs are the manifest (the contract) and each stream's Bronze Parquet footer (plan D8): column names and
  types, and the writer's metadata (`dcs.table`, `dcs.original_columns`, `dcs.parser`). It does not read the file
  channel's internal parse report, so a connector only has to write Bronze Parquet and a valid manifest. Without the
  writer's metadata the stream name stands in for the table name.
- Everything it is given is checked: the manifest key and every `bronze_uri` must lie in this tenant's `bronze/`
  zone of the platform bucket, the manifest must pass the schema and name this tenant, and streams must be unique.
- One transaction as `<tenant>_rw` behind the TenantContext guard: batch, datasets, `committed`, then a tenant-local
  audit event. Each step is idempotent; a batch ID already registered with a different manifest is refused. On the
  first commit it publishes `ingestion.batch.committed` on the org's realtime channel.
- Refusals are non-retryable (`RegistrationRefused`); the ingest run then ends as `failed`.

### 2. Raw is immutable in the database too
Triggers keep a registered batch's manifest and a dataset's description fixed (only status columns move), and the
worker role has no `DELETE`/`TRUNCATE` on either table. Profiles and review items are working data and stay writable.
Retention purges (Q7) will run as the owner role.

### 3. Tenant schema upgrades roll out canary first
- `CBM_VERSION` (now `0.1`) is recorded per tenant in `tenant_db.cbm_version`.
- At start-up the control worker starts `TenantMigrateWorkflow` once per version (`wf:tenant-migrate:platform:cbm-
  <version>`, reuse allowed only after a failure). It upgrades the canary wave, then the rest.
  - The canary wave is `chassis.tenant_migration_canary_percent` of the tenants behind (default 5 %, at least one),
    spread by a hash of the tenant ID.
  - A canary failure leaves every other tenant on the old version. A failure in either wave fails the workflow, so it
    shows in Temporal.
- New tenants are provisioned at the current version, so they never wait for a rollout.

## Consequences
- The control worker needs read access to Bronze (it already has S3 access) and `pyarrow` to read footers.
- Readers (data-api, P1-T11b) can rely on `raw_dataset.schema_snapshot` for columns without opening Parquet files.
- A tenant whose upgrade fails stays on the old schema; anything that needs the new tables fails for that tenant
  until the rollout is fixed and restarted. That failure is visible, not silent.
