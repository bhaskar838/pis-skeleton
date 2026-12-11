# ADR-0046: The transform compiler and loader (`dcs_transform`)
- Status: Accepted (P2-T9b1). Replay from Bronze is ADR-0068; secret fields and employees load as ADR-0069
  says
- Date: 2026-12-08
- Spec references: §6.1 (Bronze), §6.3 (common columns, `attributes` "no data loss", SCD-2 for dimension
  entities), §6.4 (the Mapping Spec), §8.6 (field encryption and pseudonymisation), §13 P2 (byte-identical
  replays); Phase 2 plan D4 (no LLM on the execution path), D7 (deterministic IDs) and D9 (loading); ADR-0041 (the
  CBM), ADR-0043 (the DSL), ADR-0044 (Mapping Spec v1, `mapping.mapping_spec`), ADR-0045 (core IDs)

## Context
P2-T9b turns an accepted Mapping Spec and a dataset's Bronze Parquet into `core` rows. It has two halves that change
for different reasons: the rules (what a spec means, which rows load, how versions are kept) and the worker around
them (a Temporal queue, credentials for the tenant database and the object store, resource settings). The task is
split. **P2-T9b1** (this ADR) is the library `packages/py/dcs_transform`: it compiles a spec and loads parts that are
already on local disk through a connection it is given. **P2-T9b2** is `services/transform_worker`, which downloads
the parts, opens the connection and runs the library.

The CBM v1 so far has six dimension entities (ADR-0041). Their tables keep SCD-2 versions keyed by
`(id, valid_from)`, with one current version per `id`. Quarantine tables (`core_quarantine.<entity>`) keep rows that
cannot load, with reasons, until a person releases them.

## Decision
### 1. Compiling a spec
- `compile_spec` checks the spec against Mapping Spec v1 and the CBM field dictionary (`dcs_contracts`), then
  refuses:
  - a spec that is not `AUTO_ACCEPTED` or `ACCEPTED`;
  - an entity this CBM version does not have;
  - a fact entity ("fact entities load from P2-T2b");
  - a `secret` field ("not loaded yet (field encryption)").
- Every expression is parsed and type-checked by `dcs_dsl` against its field's type, with all Bronze columns as
  text. A column the dataset does not have is an error, and so is a reserved `__dcs_*` column.
- Each entity the spec writes (the target, then each child mapping) gets one DuckDB query that reads the dataset's
  parts (`read_parquet`, the file list bound as the last parameter). Every value is a bound parameter and every
  column a quoted identifier.
- The query returns one *stage row* per source row: `id, source_pk, row_no, locator, reasons, shown, attr_values`
  and one `v_<field>` column per mapped field.
- The compiled document (`dcs_transform/1`, each entity's SQL and parameters) is written to
  `mapping.mapping_spec.compiled` by the load that used it.

### 2. What a stage row holds
- **Row filters** drop rows first (a subtotal row is not data). A filter that evaluates to null keeps the row.
- **Key and ID**: `source_pk` is evaluated per row and `id` is its core ID (ADR-0045). `ref(entity)` in a child
  mapping is resolved by the compiler, not by the DSL: it is the ID of the row the same source row creates in
  `entity`, which the spec must also create.
- **Reasons** say why a row goes to quarantine. A row with no reasons loads. The codes:
  | Code | When |
  |---|---|
  | `missing_key` | the source key is empty |
  | `duplicate_key` | a later row (by Bronze row number) has the same key; the last row wins |
  | `unreadable:<field>` | the source has a value, but a typed field (int, decimal, bool, date, timestamp) came out empty |
  | `not_allowed:<field>` | not one of an enum's values, or not shaped like a country or currency code (two or three capital letters, as the column's check requires) |
  | `out_of_range:<field>` | a decimal with more digits than its column holds |
  | `required:<field>` | a required field is empty (and was not already `unreadable`) |
- **Shown**: for a quarantined row, each field as it came out, or else the source values it read, so a reviewer sees
  what failed.
- **Attributes** (§6.3, no data loss): the spec's `attributes.<key>` expressions and, on the target only, every
  Bronze column that no expression reads, under its own name. Empty values are left out of the JSON.
- **Child rows**: a child mapping creates a row only when one of its fields that reads the source has a value. A
  member without a plan has no membership, even when the mapping also sets a constant currency. A child mapping that
  reads no column creates one row per source row.

### 3. Staging: a DuckDB sandbox, then Postgres temporary tables
- `duck.connect(workdir)` opens an in-memory DuckDB with the DSL macros installed and then locked down:
  - no extension installs or autoloading, and `enable_external_access = false` (no network);
  - `allowed_directories` set to the work directory only, which is also where DuckDB spills;
  - thread and memory caps;
  - `lock_configuration = true`, so a query cannot undo any of this.
- Stage rows are copied into a Postgres temporary table per entity (`ON COMMIT DROP`), with binary `COPY`, in batches
  (`batch_rows`). The table exists only in the load's own session and transaction.
- This replaces D9's persistent `stg_<source>.<dataset>` tables. A schema per source would need DDL and grants at
  run time, and a failed load would leave tables behind. Temporary tables need neither, and nothing outside the
  transaction can see them. Tenant migration 0006 grants `TEMPORARY` on the tenant database to `<tenant>_rw`, the
  worker's role (provisioning revoked it from `PUBLIC`).

### 4. Writing `core` and `core_quarantine`
- One transaction per load, behind an advisory lock per dataset (`transform:<dataset id>`). Any failure rolls the whole
  load back.
- **Quarantine**: the dataset's unreleased quarantine rows are deleted and the new load's are inserted, so the
  quarantine shows the latest load. Released rows (a person's decision) are kept. Each row records the key, the
  locator in the source file, the spec, the TPS version, the values shown and the reasons as `[{code, field}]`.
- **Versions** (SCD-2). A version's `valid_from` is the batch's `extracted_at`, not the time of the load, so loading
  the same Bronze again writes the same rows. For each stage row without reasons:
  | The current version of its `id` | What happens |
  |---|---|
  | none | a new current version is inserted |
  | older (`valid_from` before the batch) and different | it is closed (`valid_to`, `is_current = false`) and a new current version is inserted |
  | from the same batch and different | it is corrected in place (a corrected spec reloads its batch) |
  | newer than the batch | nothing: a late older batch does not override newer data |
  | equal in every mapped field and in `attributes` | nothing |
- "Different" compares the mapped fields and `attributes` (`ROW(...) IS DISTINCT FROM ROW(...)`). D9's stored row
  hash is not needed: the comparison runs in the same statement as the write.
- Every inserted version carries `source_refs = [{source_id, stream, source_pk}]`, `tps_version` (the current
  `mapping.tps_version`, or `0.0.0` until P2-T11 writes the first) and `batch_id`. `is_deleted` defaults to false.
- The load records an audit event `core.dataset_loaded` (actor `transform-worker`) with the spec, its version, the batch
  and, per entity, the counts: staged, quarantined, inserted, versioned, corrected.

### 5. Inputs and their checks
- `prepare(conn, tenant_id, spec_id)` reads the spec, the dataset (its Bronze columns from `schema_snapshot`) and its
  batch, which must be `committed`, then compiles. A `TransformError` there means the spec cannot load this dataset,
  so retrying cannot help.
- `load(conn, prepared, files, workdir)` takes local Parquet paths inside `workdir`. The caller (P2-T9b2) downloads
  them and passes a connection as the tenant's `<tenant>_rw` role. The connection is to the tenant's own database, so
  every row it can reach is that tenant's.

## Consequences
- The loader writes the six dimension entities of CBM v1 so far. Two pieces of D9 come later, as proposed follow-up
  tasks:
  - per-field encryption of secret identifiers and pseudonymisation of employee names (§8.6, `dcs_vault`);
  - fact entities and their money conversion, once P2-T2b adds them.
  Until then, a spec that maps a secret field or a fact entity is refused at compile time. (P2-T2b2 loads facts and
  their amounts in the base currency: ADR-0058.)
- When batches load out of order, the older batch adds no history behind a newer current version. A backfill that
  inserts closed versions into history is not part of Phase 2.
- `duplicate_key` keeps the last row of a key and quarantines the others with that reason. A reviewer sees every
  duplicate.
- The library has no Temporal, object-store or settings code, so its tests run on local Parquet: unit tests in
  DuckDB, integration tests against a real tenant database.
- Adding a DSL function needs no change here unless it reads other entities, as `ref` does.

## Alternatives considered
- **Python row-by-row loading** (rejected in D9): far slower on large sheets, and a second implementation of every
  DSL function, beside the DuckDB and Postgres ones.
- **DuckDB's `postgres` extension writing to the tenant database**: it needs an extension install and network access
  inside the sandbox, which is exactly what the sandbox forbids.
- **Persistent `stg_<source>.<dataset>` tables (D9)**: see §3. They would also keep a copy of the tenant's data
  outside `core` and its quarantine.
- **One `MERGE` statement per entity**: PostgreSQL's `MERGE` cannot close a version and insert its successor for the
  same row in one pass. Three statements give the same result and a count for each outcome.
- **`valid_from` = load time**: a replay would write new versions, and the determinism test could not pass.
