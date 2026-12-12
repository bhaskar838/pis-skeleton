# ADR-0087: Each run's own database login, and the results schema
- Status: Accepted (P3-T7b1)
- Date: 2026-12-12
- Spec references: §7.5 step 3, §7.6, §11.2; Phase 3 plan D6, D9, P3-T7b1

## Context
A tool reads one tenant's `engine_api_v1` and nothing else (§7.5). Plan D6 gives each run a login of its own instead
of one shared engine login:

- a login whose password leaks is only good until the run ends;
- each run gets its own connection limit;
- every connection names the run that made it.

Someone has to make those logins. The tool runner handles tenant data and talks to third-party code through the
launcher, so it must not hold the cluster admin URL: that is a superuser, or near enough, on every tenant database.
Plan D9 keeps a run's results in its tenant's database. They need tables and grants before the runner (P3-T7b2) can
write them.

## Decision

### 1. `dcs_engine_runs`: a login that makes run logins and reads nothing
`control_api.bootstrap` creates the cluster login `dcs_engine_runs`, or updates it on every deploy, with the password
in `DCS_ENGINE_RUNS_PASSWORD`. It has these attributes: `LOGIN NOINHERIT CREATEROLE NOSUPERUSER NOCREATEDB
NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 20`.

It holds each tenant's `<tenant>_engine_ro` `WITH ADMIN OPTION, INHERIT FALSE, SET FALSE` (Postgres 16's grant
options). That lets it grant `engine_ro` to a new role, but not use `engine_ro`'s privileges itself. Provisioning
grants a new tenant's `engine_ro`; bootstrap grants those already there, so a re-run repairs a missing grant.

Under Postgres 16's rules for CREATEROLE, it can change or drop only the roles it holds ADMIN OPTION on: the run
logins it made. It cannot touch a tenant's `owner`, `rw` or `ro`, it cannot make a SUPERUSER or BYPASSRLS role, and it
has no CONNECT on any tenant database. It connects to the cluster's `postgres` database only.

### 2. A run's login
`tool_runner.credentials.RunLogins` uses `dcs_engine_runs` to do three things.

**`grant(tenant, run, valid_until)`** makes the login `<tenant>_run_<the run ID's 32 hex>`. The name is 49
characters, inside Postgres's 63, and is checked against the tenant and run ID patterns before any SQL. The login:

- has `CONNECTION LIMIT 2`;
- is `VALID UNTIL` the run's deadline (a time zone is required);
- holds no other attribute;
- is a member of `<tenant>_engine_ro` with `INHERIT TRUE, SET FALSE`: it reads what `engine_ro` reads and cannot
  become it.

Its password is 32 random bytes, which the server receives only as a SCRAM-SHA-256 verifier. The plain text is
returned once, for the launcher's `RunSpec`, and `RunLogin`'s repr hides it. When a retry grants a run again, the
earlier login is dropped first, so each attempt gets a new password.

**`revoke(tenant, run)`** runs once the run's sandbox is removed, and its database relay with it: `NOLOGIN`, then
`DROP ROLE`.

**`sweep()`** drops run logins whose `VALID UNTIL` passed more than five minutes ago, so a runner that died mid-run
leaves nothing for long. Postgres already refuses an expired password at login, so the sweep only tidies up.

When a tenant is deprovisioned, `drop_database` drops its leftover run logins before its four roles. An admin without
ADMIN OPTION on them (a managed Postgres whose admin is not a superuser) leaves them to the sweep.

### 3. The `results` schema (tenant migration 0014, CBM 0.13)
The baseline (0001) already creates the `results` schema. Its default privileges give `rw` SELECT, INSERT, UPDATE and
DELETE, give `ro` SELECT, and give `engine_ro` nothing. 0014 adds five tables:

- **`tool_run`**: one row per run. It holds the tool and version, the image digest, the trigger and who triggered it,
  the parameters, the DRP snapshot it read, the limits, the status (`queued` … `timed_out`), the attempt, progress,
  the exit code, the result's status and message, the rejected stdout lines, the seconds and three times. `failure`
  is a reason code matching `^[a-z][a-z0-9_]{0,63}$`, never the tool's words.
- **`insight`**: one row per insight of a validated InsightResult, unique per run and key.
- **`artifact`**: the files a run declared: kind, file name (no `..`), size, SHA-256 and object key. The object
  itself goes to the tenant's S3 prefix (P3-T7c).
- **`action_proposal`**: a proposal with its governance level (0–4), open until a person decides. Proposals are
  stored and decided, never executed (plan D9).
- **`action_decision`**: append-only. `rw` loses UPDATE, DELETE and TRUNCATE on it.

The data-api reads all five as `ro`. `engine_ro`, and so every run login, has no USAGE on the schema, so a tool never
reads another tool's results.

### 4. Tests
The integration tests run against real Postgres.

- **A run's login, before, during and after the run:**
  - it reads its tenant's `engine_api_v1`;
  - `core`, `results`, `drp` and `audit_local`, creating a table or a temporary table, and SET ROLE to `rw` or
    `engine_ro` are all refused;
  - a third connection is refused;
  - another tenant's database and the Control DB are refused;
  - after revoke, its password no longer works.
- **Retries and expiry:** a retry's grant ends the earlier password. An expired login is refused at once and swept
  after the grace.
- **`dcs_engine_runs`:**
  - the grant options and attributes are as in §1;
  - it cannot SET ROLE to `engine_ro`, change or drop a tenant's roles, grant itself `rw`, or create a SUPERUSER or
    BYPASSRLS role;
  - it cannot connect to a tenant database;
  - bootstrap restores a revoked grant;
  - deprovisioning drops leftover run logins.
- **The `results` grants:**
  - `rw` writes all five tables;
  - decisions are never changed;
  - `ro` reads and cannot write;
  - `engine_ro` has no privilege on any of them;
  - the reason code and file name checks hold.

## Alternatives considered
- **The tool runner holds the cluster admin URL**: the service that talks to third-party code would be superuser on
  every tenant database.
- **One engine login per tenant, shared by its runs** (plan D6's rejected option): a leaked password outlives the
  run, there is no per-run connection limit, and a connection does not say which run made it.
- **`dcs_engine_runs` inheriting each `engine_ro`**: it would read every tenant's engine views, and with a CONNECT
  grant, every tenant's database.
- **A control workflow that makes the login for each run**: another hop on every run, and the control worker would
  need the admin URL. The tool runner would hold the password anyway, to hand it to the launcher.
- **Results in the Control DB** (plan D9's rejected option): tenant data would sit outside the tenant's database.

## Consequences
- `DCS_ENGINE_RUNS_PASSWORD` is a new deployment secret. `make env` appends it to an existing `.env`, and
  control-migrate refuses to start without it.
- A run's login, like any Postgres login, reads the shared catalogs, so it sees every database and role name and
  therefore every tenant ID. It can also connect to the cluster's `postgres` database, where PUBLIC keeps Postgres's
  default CONNECT and TEMPORARY. It reads no tenant data there. P3-Q5 asks whether to revoke PUBLIC's defaults.
- P3-T7b2 builds `ToolRunWorkflow` on these pieces: grant before the launch, revoke after the sandbox is removed, the
  sweep on a schedule, and the results written as `rw`.
