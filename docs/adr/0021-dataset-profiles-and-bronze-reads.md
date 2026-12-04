# ADR-0021: Dataset profiles and Bronze reads
- Status: Accepted (P1-T11b)
- Date: 2026-12-04
- Spec references: §2 P1 ("unknown in, known out"), §3.3 / §4 (DuckDB + Polars, no warehouse), §8.2
  (TenantContext), §11.2 (raw registry), §14.6 (isolation tests); plan D8 (Bronze keeps values as received), D9
  (data-api reads Bronze), ADR-0011 (panel settings), ADR-0018 (registry and its roles)

## Context
After registration (ADR-0018) a dataset is a row in the tenant's raw registry and a set of Parquet parts in Bronze.
The customer needs to see it: the list, the columns, the rows as received, and a first idea of what each column
holds. Floor 2 needs the same profile to start mapping. Two questions: where the profile is computed, and how
data-api reads Bronze rows without a second credential path or a route around the TenantContext.

## Decision
### 1. Profiles run on the control worker, after the file shows as ingested
- `registry.profile_batch` is a second activity on queue `registry`, next to `registry.register_batch`. Only the
  control worker holds tenant DB credentials (ADR-0018), and a profile writes `dataset_profile` and
  `column_profile` as `<tenant>_rw`.
- The ingest workflow calls it **after** `finish(ingested)`. The customer sees the dataset at once. Its profile
  follows and is announced as `dataset.profiled`. A profile that still fails after its retries is logged in the
  workflow and leaves the dataset `registered` (profile "pending"). It never fails the run, because the data is in.
- Each dataset is profiled and written in its own transaction: profile rows plus `status = 'profiled'`. Inserts use
  `ON CONFLICT DO NOTHING`, so a retried activity changes nothing. A dataset whose parts cannot be read (missing,
  broken footer, `bronze_uri` outside the tenant's zone) is skipped and logged, and the others go on.

### 2. DuckDB in-process, over local copies, sandboxed
- The worker downloads the dataset's parts with its own S3 client into a fresh temporary directory and runs
  DuckDB (MIT) in memory over them.
- **Sandbox.** DuckDB may read and write only that directory: `allowed_directories`, then
  `enable_external_access = false`. Extension install and autoload are off, and `lock_configuration` is set
  before the first query. Tests prove that reading another path, `INSTALL`/`LOAD httpfs`, URLs and changing the
  settings back all fail.
- **SQL text.** Column names come from customer files. They only ever appear as quoted identifiers (`"` doubled),
  under generated aliases. Values never appear in SQL text. The file list is a bound parameter.
- **Sizing.** Threads, memory and the temp directory are deployment settings of the worker container
  (`DCS_PROFILE_THREADS`, `DCS_PROFILE_MEMORY_MB`, `DCS_PROFILE_TEMP_DIR`).

### 3. What a basic profile holds
- Per dataset: row count, rows read, `sampled`, column count, profiler version (`basic-1`), and the count of
  columns per inferred type.
- Per column:
  - name and original header;
  - **missing**: NULL, or blank after trimming spaces, tabs, line breaks and no-break spaces;
  - a **distinct estimate** (HyperLogLog, `approx_count_distinct`);
  - min/max length;
  - the **inferred type**, plus its format and its min/max (the values as received, ordered by parsed value);
  - the share of values that matched each candidate type.
- **Types**, checked in this order: boolean (`true/false/yes/no/y/n`), integer, decimal (with scale), percentage,
  date, datetime, time. Otherwise `text`; `empty` when the column has no value.
  - Numbers have no leading zero: `007` stays text, because PINs and account numbers are identifiers. Thousands
    groups may be `1,234,567` or Indian `12,34,567`. European decimal commas (`1.234,56`) stay text for now:
    Floor 2 decides with the locale.
  - Dates come from a fixed list of formats, each with a shape test before the parser. A 4-digit year is required
    where the format says so.
  - **Day-first wins.** When a day-first format and its month-first twin both fit every value, the column is the
    day-first date (India and Europe first) and is marked `ambiguous`.
- **Every value must fit.** Candidates come from the first 10,000 rows (a column empty there keeps every check).
  They are then verified over all rows read, and a type is kept only if *every* non-empty value passes. The sample
  saves work and never decides a type alone.
- **Large tables.** The panel setting `wheels.profile_full_scan_rows` (default 10,000,000) limits how many rows are
  read. Above it, the first parts up to about that many rows are profiled and the profile says `sampled`. Counts
  then refer to the rows read (`counts_over: scanned_rows`). For scale: a million rows of 20 columns take about
  12 seconds per DuckDB thread. Each part holds row groups of up to 65,536 rows, so threads help.

### 4. data-api reads Bronze rows with pyarrow, behind the TenantContext
- Routes, all `studio:read` (owner, admin, data manager, analyst):
  - `GET /v1/datasets`: keyset cursor over `(created_at, id)`, filters `source_id` and `batch_id`;
  - `GET /v1/datasets/{id}`: columns, origin, the manifest's warnings for that stream;
  - `GET /v1/datasets/{id}/rows?cursor=&limit=`: limit at most 1,000;
  - `GET /v1/datasets/{id}/profile`: `pending` until profiled.

  Registry data is read as `<tenant>_ro` through `TenantPools`. `bronze_uri` is never returned.
- **Rows by row number.** `__dcs_row_number` is 1..N across parts and row groups (D8). The reader lists the parts,
  reads each footer once with ranged GETs and indexes row groups by first row number. A page reads one or two row
  groups. Bronze is immutable, so indexes and decoded row groups are cached (LRU, `DCS_BRONZE_CACHE_MB`).
- **Checked twice.** Before any object is read, the registered `bronze_uri` is checked again against the request's
  TenantContext (`dcs_common.objects.zone_prefix`: same bucket, the tenant's `bronze/` zone, no `..`). An isolation
  test forges a row in tenant A's registry pointing at tenant B's Bronze: the read is refused with 404.

### 5. Refinement of plan D9: no httpfs
D9 said data-api reads Bronze with DuckDB's `httpfs` extension. We keep DuckDB for scans (the profiler) and drop
`httpfs`:
- `httpfs` is downloaded at run time unless it is bundled. That is a network fetch of executable code in a
  production service, and it would have to be allowed out of the sandbox.
- It would be a second S3 credential path next to boto3, configured as SQL secrets, outside the code that
  enforces the zone check.
- For a page of rows, pyarrow over ranged GETs reads exactly the row groups needed. DuckDB would add nothing.

Production keeps the D9 direction on credentials: data-api gets a read-only role (`GetObject` and `ListBucket`
under `tenants/*/bronze/`). Per-tenant STS session policies come with the AWS deployment phase. Dev shares the
local S3 key.

### 6. Shared object helpers
`dcs_common.objects` holds:
- `split_s3_uri` and `zone_prefix` (the zone check);
- paginated `list_objects`;
- `RangedObject` / `open_ranged`, a seekable read-only view whose reads are ranged GETs.

Registration, the profiler and data-api all use them; `control_api.registry` no longer keeps its own copy.

## Consequences
- A dataset is usable before its profile exists; the UI shows "profiling…" until `dataset.profiled`.
- Profiles are first-pass hints, not types. Bronze stays text, Floor 2 maps and types it, and nothing is re-parsed
  to change a type.
- The control worker needs temp disk for the parts it profiles (up to about `wheels.profile_full_scan_rows` rows).
- Contract additions (`dcs_contracts.workflows`): `registry.profile_batch`, `ProfileBatchInput`,
  `ProfileBatchResult`. They are additive; the manifest contract is unchanged.
