# ADR-0013: Parse sandbox, documents image, restore runner and the MSSQL edition
- Status: Accepted (sandbox built in P1-T3b; documents image built in P1-T7a, ADR-0028; restore runner with P1-T5a/T5b)
- Date: 2026-12-03
- Spec references: §5.7 (format registry, "restore into an ephemeral DB container"), §8 threat "malicious uploaded
  file" ("sandboxed parsers: non-root, seccomp, no network"), Phase 1 acceptance "parsers run without network and as
  non-root (verified by test)"; Phase 1 plan D2–D5; ADR-0011 (deployment-owned values), ADR-0015 (scan first)

## Context
Every received file is hostile until proven otherwise. Virus scanning (ADR-0015) catches known malware, not a
crafted spreadsheet that exploits a parser library. Parsing must therefore happen where a compromised parser can
reach nothing: no network, no credentials, no other tenant's data, no way to keep anything after the job.

parse-worker needs the opposite: S3, the Control DB, Temporal and Redis. The two jobs cannot share a process.

## Decision
### 1. The parse sandbox (`services/parse_sandbox`, plan D2), built in P1-T3b
- **A separate container** started with `network_mode: none`, `user: 10001:10001`, `read_only: true`,
  `cap_drop: [ALL]`, `no-new-privileges`, `mem_limit`, `pids_limit`, `cpus` and a small tmpfs for `/tmp`. Its only
  writable places are two volumes: `parse-scratch` (disk, because received files reach 20 GB) and `parse-sock` (the
  Unix socket). It holds no credentials and has no environment beyond its own limits.
- **Protocol** (`parse_worker.sandbox_protocol`): one Unix-socket connection per job. parse-worker sends a request
  (parser name, sniff result, size), waits for `ready`, then streams the landing object straight from S3. The
  sandbox answers with dataset descriptions followed by the Parquet bytes. The socket is mode 0660, group 10001;
  parse-worker joins that group (`group_add`), and nothing else mounts the volume.
- **One process per job** (`parse_sandbox.job`). Before opening the file the job caps itself on Linux:
  - address space (`DCS_SANDBOX_JOB_MEMORY_MB`, default 1536, 1280 in compose), CPU time, file size, open files;
  - no core dumps;
  - Arrow limited to one thread.

  The server kills a job after `DCS_SANDBOX_JOB_TIMEOUT_S` (default 3600 s) of wall-clock time and runs at most
  `DCS_SANDBOX_MAX_JOBS` jobs at once. A job crash, memory exhaustion or timeout quarantines that file
  (`PARSE_FAILED` / `PARSE_TIMEOUT`); the sandbox keeps serving. Job directories are named by the server, deleted
  after every job, and swept at start.
- **No file content in logs or replies.** A parser's own `ParseError` carries a reason code and a detail written
  not to contain file values. Any other exception is reported by its type name only, because messages from parsing
  libraries often quote the data.
- **The worker trusts nothing the sandbox returns.** Frames are capped at 16 MiB. Descriptions are validated:
  dataset and part names are matched against the writer's patterns, counts and checksums must add up, and output is
  capped at 8 times the input with a 256 MiB floor. Every part is hashed again before upload (`bronze_store`).
- **Fail closed.** parse-worker asks the sandbox for its self-check (`selfcheck.facts`) and refuses one that is not
  isolated. Isolated means: non-root, `CapEff` 0, `NoNewPrivs`, loopback only, no outbound connection, no DNS and a
  read-only root. It asks before every job, because a sandbox can be redeployed between two files; a sandbox that
  is not isolated fails the run without retries (`SandboxNotIsolated`).
- **What comes out of the file stays out of Temporal.** `ingest.parse` uploads the parts to the tenant's Bronze
  zone with the same SSE-KMS key and Object Lock retention as the landing copy. It then writes a parse report
  (`bronze/<source>/_reports/batch=<id>.json`) with every dataset's description. Table names, column headers and
  locators come from the file, so the workflow gets counts only, like file names, which never enter its history.
- **Verified by test** (`services/parse_sandbox/tests/test_isolation.py`). It starts the real image with these flags
  and checks the self-check. It then sends real jobs through the Unix socket from inside the container. A probe
  parser reports what the *job process* can reach, including its address-space limit. Other test parsers hog
  memory, crash and leak a message, and must become quarantine reasons while the sandbox keeps serving.
- Settings are **deployment-owned** (ADR-0011 §3): they size the sandbox container and change with it.
  - The sandbox reads `DCS_SANDBOX_*`.
  - parse-worker reads the socket path and its own timeout from `ControlSettings`.
  - Parser families on/off remain panel settings (P1-T12c).

Not chosen: running parsers in parse-worker under `unshare -n` (needs privileges inside Docker), or seccomp profiles
written by hand for now. The container flags give the same "no network, no privilege" guarantee with a test, and a
seccomp profile can be added to the compose/Kubernetes spec later without code changes.

### 2. Documents and OCR in their own image (`parse-docs`, plan D3), built in P1-T7a
Docling, pdfplumber and Tesseract (eng + hin) pull in PyTorch and models of several GB. They get their own image and
task queue `parse-docs`, with the same sandbox rules, so the main sandbox image stays small.
Built as decided in ADR-0028, which also adds the job settings heavy engines need (`DCS_SANDBOX_JOB_ENV`, a
`TMPDIR` per job, `DCS_SANDBOX_JOB_OPEN_FILES`).

### 3. Ephemeral restore runner (plan D4), built in P1-T5a
`.sql`, `.dump`, `.bak` and `.bacpac` files are restored into a throw-away database container on an internal network
with no egress, exported table by table to Parquet, and destroyed. Dev/CI use a dedicated rootless Docker-in-Docker
`restore-runner` service (never the host Docker socket); staging/prod use Kubernetes Jobs (IaC in P9).

**Changed by ADR-0034 (P1-T5a, founder to confirm, P1-Q9):** no Docker-in-Docker. The database server runs inside
a restore sandbox job (the parse sandbox server with PostgreSQL and MariaDB in its image), under the same isolation
as `parse-sandbox`, and the container runs one job per start. SQL Server backups follow the same design in an image
of their own, on SQL Server 2025 Express (ADR-0035, P1-T5b).

### 4. MSSQL backups restore into SQL Server Express (plan D5, P1-Q1), built in P1-T5b
Express is free and licensed for production use, with a 10 GB per-database limit. The spec's Developer edition
forbids production use, and restoring customer backups to extract their data is production use. Backups above
10 GB go to the concierge queue with a clear message. **Founder confirmed Express on 2026-12-03.**

## Consequences
- The acceptance criterion "parsers run without network and as non-root" is a test that runs in every integration
  run. It builds the image from the checkout, or uses `DCS_TEST_SANDBOX_IMAGE`.
- Every file crosses the socket twice (in, then out as Parquet). That costs I/O, not memory: both directions stream.
- One more always-on container in dev (`parse-sandbox`, about 100 MB idle, capped at 3 GB).
- Parser authors write normal Python; isolation is the container's job. They must raise `ParseError` with a
  data-free detail, and must not rely on the network, threads or writing outside the job directory.
