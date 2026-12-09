# ADR-0047: The transform worker and its Control DB role
- Status: Accepted (P2-T9b2)
- Date: 2026-12-08
- Spec references: §8.2 (database-per-tenant, least privilege), §8.6 (secrets), §0 rule 4 (LLM output is a spec,
  never code); Phase 2 plan D4 (no LLM on the execution path), D8 (a `TransformWorkflow` on queue `transform`, run
  by a transform worker without the gateway) and D9 (loading); ADR-0011 (the control panel), ADR-0044 (the LLM
  boundary), ADR-0046 (the compiler and loader)

## Context
`dcs_transform` (ADR-0046) loads a dataset given a connection to the tenant database as `<tenant>_rw` and the Bronze
parts on local disk. Something has to run it: take a spec ID, open that connection, copy the parts and call the
library. Plan D8 puts this on its own queue and in its own process, so the process boundary backs up the import
boundary of D4.

To connect, the worker needs the tenant's `rw` password, which is sealed in the Control DB's `credential` table
under the tenant's data key. Two roles already read that table:
- the control worker connects as `dcs_control_app`, with read and write access to most control tables;
- data-api connects as `dcs_control_reader`, which a restrictive policy limits to `tenant_db_role:ro` credentials.

Neither fits a process that only loads data.

## Decision
### 1. The workflow
- `TransformWorkflow` (queue `transform`) runs one activity, `transform.load_dataset(org_id, tenant_id, spec_id)`.
  The download and the load need the same local disk, so they are one activity.
- The load is one transaction, so an attempt that died wrote nothing. Retries: up to 5 attempts, starting at 10
  seconds and backing off to 5 minutes. The activity heartbeats every 20 seconds (timeout 2 minutes) and may run for
  up to 4 hours.
- A refusal (`TransformRefused`) is not retried. It covers:
  - a spec that does not compile (ADR-0046) or is not accepted;
  - Bronze outside the tenant's zone, no Bronze parts, or more Bronze than the panel allows;
  - an org and tenant that do not belong together;
  - a value the tenant database refuses (`DataError`).
  Messages name spec paths, settings and error classes, never cell values.
- The mapping workflow (P2-T6a) starts it after an automatic acceptance, and the Mapping Workbench (P2-T13b) after a
  person accepts.

### 2. A Control DB role for the worker: `dcs_control_transform`
- `control_api.bootstrap` creates it with the other roles (`DCS_CONTROL_TRANSFORM_PASSWORD`). Control migration 0006
  grants it `SELECT` on three tables and nothing else:
  - `tenant_key`, to unwrap the tenant's data key;
  - `credential`, through a restrictive policy `credential_transform_rw_only` (`kind = 'tenant_db_role:rw'`);
  - `platform_setting`, for panel values.
- It has no `INSERT`, `UPDATE` or `DELETE` anywhere. It cannot read `platform_secret`, `org`, `tenant_db`, users,
  memberships or sources. (ADR-0058 later adds an org's business profile, for its base currency, and the three
  `membership` columns that `org`'s row policy reads.)
- The worker reads with the org scope (`app.org_id`) of the load it runs. The tables' org-scope policies are a guard
  against a query that forgets its filter. The privilege boundary is the grants and the restrictive policy, as for
  the other roles. Even a session that sets platform scope reads only `rw` credentials. The worker needs those for
  every tenant anyway, because it loads every tenant.
- The sealed credential's AAD names its tenant (`dcs:v1:<tenant>:tenant_db_role:rw`). The worker checks it against
  the tenant it was asked to load before opening it. The tenant connection then passes the TenantContext guard
  (`current_database()`), as everywhere else.
- `ConfigRegistry(values_only=True)` reads panel values without loading sealed secrets, which this role may not
  read. A call to `secret()` is refused.

### 3. Panel settings (Fuel lines)
| Key | Default | Range |
|---|---|---|
| `fuel_lines.transform_threads` (DuckDB threads per load) | 2 | 1 to 32 |
| `fuel_lines.transform_memory_mb` (DuckDB memory per load, then spill to disk) | 1024 | 256 to 65,536 |
| `fuel_lines.transform_batch_rows` (rows per `COPY` into the tenant DB) | 10,000 | 100 to 1,000,000 |
| `fuel_lines.transform_max_bronze_mb` (the largest dataset a load downloads; above it, a refusal) | 4096 | 1 to 1,048,576 |

### 4. Bronze on the worker's disk
- The registry's `bronze_uri` is checked against the tenant's `bronze/` zone again (`zone_prefix`), as every reader
  does.
- The parts are listed and their total size checked before any download. They are then copied to a new directory
  under `TMPDIR` (the `transform-work` volume in compose), which DuckDB's sandbox is limited to (ADR-0046). The
  directory is removed when the load ends, whether it succeeds or fails. Only a killed process leaves one behind;
  the volume is scratch space.

### 5. Running it
- One load at a time per process (`max_concurrent_activities = 1`), so threads and memory are per process. More
  loads at once means more replicas.
- When a load finishes, `core.dataset_loaded` goes to the org's live channel with the counts per entity. The audit
  event lives in the tenant database (ADR-0046).
- In compose, `transform-worker` uses the shared Python image and gets:
  - the Control DB as `dcs_control_transform`;
  - the key volume, to open the credential;
  - S3, Temporal and Redis;
  - its own working disk.
- In production, its AWS role needs only `kms:Decrypt` on tenant keys and read access to the `tenants/*/bronze/`
  prefixes. The deployment code that does not exist yet must give it exactly that.
- The import-linter contract of D4 lists `transform_worker`, and the boundary test checks that it does.

## Consequences
- A fourth Control DB password exists. `make env` appends it to an existing `.env`, and `control-migrate` must get
  it in every environment.
- Panel values reach the worker within the registry's cache time (3 seconds), so a change applies from the next
  load.
- The workflow reports a refusal as a failed workflow with the reason. Until the Workbench shows loads (P2-T13b),
  the reason is visible in Temporal and in the starting workflow.

## Alternatives considered
- **Run the activity on the control worker (queue `registry`)**: it already holds the credentials. But it would put
  long DuckDB loads beside provisioning and tenant upgrades, and D8 wants a separate process.
- **Connect as `dcs_control_app`, as the parse worker does**: write access to every control table for a process
  that needs to write none.
- **Widen `dcs_control_reader` to `rw` credentials**: data-api, which serves customer requests, would be able to
  open write credentials.
- **Pass the password in the workflow input**: it would sit in Temporal's history.
