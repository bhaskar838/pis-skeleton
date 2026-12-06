# ADR-0034: SQL dumps restored in a one-job restore sandbox
- Status: Accepted (P1-T5a). **Changes plan D4 / ADR-0013 §3 (Docker-in-Docker restore runner): founder to confirm
  (open question P1-Q9).**
- Date: 2026-12-06
- Spec references: §5.7 ("SQL dumps | .sql .dump .bak .bacpac | restore into an ephemeral DB container → export
  tables"; "never silently dropped"), §8 (malicious uploaded file), plan D4, plan D8 (values as received); ADR-0013
  (parse sandbox), ADR-0024 (archives), ADR-0028 (a sandbox image of its own), ADR-0031 (archive members handed to
  another queue)

## Context
A database dump is not a table file. To read one reliably it has to be restored into the database it came from:
PostgreSQL's `COPY` blocks, MySQL's conditional comments, partitioned tables and `pg_dump -Fc` archives defeat any
SQL text parser. A dump is also a hostile program: `psql` and the `mysql` client run shell commands (`\!`,
`system`), read and write files (`\copy`, `\o`, `LOAD DATA LOCAL`), and the server runs whatever functions the
dump defines. CVE-2025-8714 was exactly this: a crafted dump running commands in the restoring `psql`.

Plan D4 put each restore in a throw-away database **container** started by a rootless Docker-in-Docker
`restore-runner` service. Building it showed three problems:
- **DinD needs privileges.** Rootless DinD still needs `--privileged` (or `SYS_ADMIN` with seccomp and AppArmor
  off) to nest containers on Docker Desktop and most CI runners. The one service that runs hostile dumps would be
  the least isolated container in the stack, the opposite of ADR-0013.
- **It is a second sandbox design.** The restore runner would need its own job protocol, limits, output checks and
  self-check, all of which the parse sandbox already has and tests.
- **Production does not use it.** Staging and production run jobs as Kubernetes/ECS tasks (P9), so DinD would be
  dev-only code.

## Decision
### 1. A restore sandbox: the parse sandbox server, with database servers in its image
- **Image.** A new image (`infra/docker/restore.Dockerfile`, about 1 GB) runs the same `parse_sandbox` server with
  a registry of one parser, `restore` (`DCS_SANDBOX_REGISTRY=restore_runner.registry:registry`). It holds
  PostgreSQL 18 (PGDG) and MariaDB 11.8 (Debian trixie, which reads MySQL 8's `utf8mb4_0900_*` collations). No
  Python database driver: the servers' own clients run as separate processes.
- **Same isolation as `parse-sandbox`.** No network at all, uid 10001, read-only root, no capabilities, no
  privilege gain, memory, PID and CPU caps. Its own socket and scratch volume, shared only with its worker.
- **The database runs inside the job.** For each dump the job process starts a fresh server in its job directory
  (`initdb` / `mariadb-install-db`), on a Unix socket only (`listen_addresses=''`, `--skip-networking`). The job's
  limits apply to the server too: address space, open files, file size and CPU time are inherited.

### 2. One job per container start
- `DCS_SANDBOX_ONE_JOB=true`: the first `parse` or `expand` claims the server. Every later connection, self-checks
  included, is closed unanswered. When the job ends the process exits, and the container restarts
  (`restart: unless-stopped`).
- **Why.** A timed-out job is killed, but the database server it started would live on. When PID 1 exits, the
  kernel kills everything in the container. The container's `/tmp` is a tmpfs and goes too. At every start the
  server empties the scratch volume (files as well as job directories). So nothing a dump started or wrote survives
  its job.
- **The worker waits.** `restore-worker` (queue `restore`, one activity at a time) talks to one restore sandbox.
  A refused or closed connection is the retryable `SandboxUnavailable`. Between two members of one archive,
  `ingest.archive_documents` waits up to 3 minutes for the restarted sandbox's self-check
  (`ensure_isolated(..., wait_s=...)`). Every new instance is checked isolated before it gets a file.

### 3. Restoring as a role that is not a superuser
- **PostgreSQL:**
  - The superuser only creates role `restorer` (`LOGIN CREATEDB`) and database `restore`, before the dump's first
    statement.
  - Plain dumps go through `psql -X -v ON_ERROR_STOP=0` as `restorer`, after `\restrict <random key>`: no
    backslash command in the dump runs (`\!`, `\o`, `\copy`, `\connect`, its own `\restrict`). This is the
    CVE-2025-8714 fix, applied to every dump.
  - `pg_dump -Fc` archives go through `pg_restore --no-owner --no-privileges --no-tablespaces
    --no-security-labels --no-subscriptions --no-publications`.
  - `restorer` cannot run programs (`COPY ... PROGRAM`), read server files or load untrusted languages. No
    extension beyond the stock contrib modules is installed, and only trusted ones can be created.
- **MariaDB:**
  - The dump goes through `mariadb --force --binary-mode --local-infile=0` as `restorer`. Binary mode turns off
    client commands (`system`, `\!`, `source`).
  - `restorer` has data and schema privileges on `*.*`, but not FILE, PROCESS, SUPER, RELOAD, SHUTDOWN, GRANT
    OPTION, CREATE USER or EVENT.
  - The server runs with `--secure-file-priv` in the job directory, `--local-infile=0` and the event scheduler
    off.
  - `*.*` includes the system schema, but no superuser session runs anything once the dump is in, so what the dump
    writes there is never acted on.
- **Reading back as the same role.**
  - Tables are listed and exported by `restorer`, never by the superuser, so a function or view the dump planted
    cannot run with more rights than the dump had.
  - PostgreSQL export sessions pin `search_path=pg_catalog,pg_temp` (`PGOPTIONS`). A dump that changes its
    database's `search_path` and shadows `format_type` gets the catalog's own function anyway. A test proves this.
- **Failures.** A statement that fails (a missing role, extension or engine, a line that is not SQL, a refused
  command) is counted and skipped, never quoted. Every table of the dump carries the warning "N statement(s) of
  the dump could not be restored".

### 4. What is read
- **Dialect** from the first 64 KB (`restore_runner/dialect.py`):
  - a `PGDMP` archive;
  - PostgreSQL, MySQL / MariaDB, SQLite or SQL Server script, by the marks each shows most;
  - plain standard SQL with no marks goes to PostgreSQL.
- A **SQLite** `.dump` is replayed into a new SQLite file with Python's `sqlite3` (`ATTACH`/`DETACH` denied by an
  authorizer, no extensions). The existing `sqlite` parser reads it, including the `sqlite_schema` dataset.
- A **SQL Server** script is quarantined `UNSUPPORTED_FORMAT` for now. P1-T5b brings SQL Server Express for
  `.bak` / `.bacpac`, and may take T-SQL scripts too.
- **Every table** becomes a dataset:
  - every database the dump made (not views, materialised views or foreign tables);
  - a partitioned table once, whole;
  - empty tables too.
- **Values** are the server's own text (plan D8):
  - PostgreSQL `COPY ... TO STDOUT` text;
  - MariaDB `HEX(CONVERT(col USING utf8mb4))`, so tabs, newlines and the word `NULL` stay unambiguous;
  - binary columns as `0x…`, `BIT` as its number, spatial values as WKT.
- **Declared types** are Bronze metadata (`dcs.source_types`). Rows are located `row=N`.
- **Names and locators:**
  - Names: `customers`; `sales.orders` for a PostgreSQL schema other than `public`; the database in front when
    more than one database holds tables (`other.t2`).
  - Locator: `{database?, schema (PostgreSQL), table}`.
- No table at all is `NO_TABLES_FOUND`.

### 5. Routing, and archives with more than one other queue
- In the main registry, `RestoreRoute` claims sniffed formats `sql` and `pgdump` and routes them to queue
  `restore`. A received dump runs `ingest.parse` there, and waits up to a day for a worker, like a document.
- **Archive handover generalised (ADR-0031):**
  - A handed member records its `queue`, and `ArchiveOutcome.queues` lists the queues members wait on, in the
    archive's order.
  - The workflow runs `ingest.archive_documents` on each queue in turn, passing `queue`.
  - Each run parses its own queue's members. While members still wait on a later queue, it writes the state back
    with its outcomes and datasets. The last run writes the report.
  - A retry finds its members already done in the state. A state still lists members an earlier queue finished;
    every member still waiting must be listed.
  - **Replay:** runs recorded before `queues` (no `queues`, input without `queue`) replay as one parse-docs step,
    as before. States written before `queue` hand everything to parse-docs.

### 6. Deployment
- Compose:
  - `restore-sandbox`: `mem_limit` 4 GB, 1 job, `DCS_SANDBOX_JOB_MEMORY_MB=4096`,
    `DCS_SANDBOX_JOB_OPEN_FILES=4096`, `DCS_SANDBOX_MAX_OUTPUT_FILE_MB=65536`, timeout 13,800 s.
  - `restore-worker`: `DCS_PARSE_TIMEOUT_S=14100`, under the workflow's four-hour parse step.
  - Both are in the default stack: SQL dumps work after `make dev`.
- **Production (P9):**
  - One task per job is the natural fit: the same image and settings, no restart policy needed.
  - Docker's restart back-off (it doubles while a container lives under 10 s) only slows a burst of tiny dumps in
    dev.

## Consequences
- The restore path reuses the parse sandbox's protocol, limits, output checks and self-check. No privileged
  container, no Docker socket and no nested containers anywhere.
- **Not covered yet:**
  - **Cluster dumps.** `psql` refuses `\connect` in restricted mode, so a `pg_dumpall` cluster dump restores
    into one database: tables of the same name in two databases collide and the second one's rows join the first.
    Single-database dumps, including `pg_dump --create`, are unaffected.
  - **MySQL objects that name a missing account.** Views and routines with a `DEFINER` naming an account that does
    not exist fail and are counted; tables are unaffected.
- **Cost of the restart:** a restore container restarts after every job, a few seconds, and starting a server
  takes 2 to 5 s per dump.
- **Disk:** the scratch volume holds the dump plus the restored database while a job runs, often several times
  the dump. Size it with the upload limit in mind.
- **New code:**
  - The new workspace package is `services/restore_runner` (pure Python).
  - The main image includes it but never runs it: it has no database server.
  - The integration test builds the restore image (or uses `DCS_TEST_RESTORE_IMAGE`) and runs it as compose does.
- **Licences:** PostgreSQL (PostgreSQL License) and MariaDB server and client (GPL-2.0) are separate programs in
  the image. Nothing links against them.
