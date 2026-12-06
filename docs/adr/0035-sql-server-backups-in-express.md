# ADR-0035: SQL Server backups restored into SQL Server 2025 Express
- Status: Accepted (P1-T5b)
- Date: 2026-12-06
- Spec references: §5.7 ("MSSQL backups | .bak .bacpac | Restore into an ephemeral `mssql` container"; "never
  silently dropped"), §8 (malicious uploaded file), plan D5 (Express, larger backups to the concierge queue), plan D8
  (values as received); ADR-0013, ADR-0034 (the one-job restore sandbox), ADR-0031 (archive members handed to
  another queue), P1-T8b (concierge cases)

## Context
A `.bak` is a SQL Server backup; a `.bacpac` is a schema-and-data export (Azure SQL's usual one). Only SQL Server
reads either. Plan D5 chose **Express** (free, production use allowed) over Developer, whose licence forbids
production use, and sends backups too large for Express to the concierge queue. The founder confirmed Express on
2026-12-03.

ADR-0034 restores SQL dumps inside a one-job restore sandbox. SQL Server needs its own image: Microsoft ships it as an
Ubuntu-based container image, and it cannot be installed on the Debian base the other sandboxes use.

## Decision
### 1. A SQL Server restore sandbox: ADR-0034's design on Microsoft's image
- **Image.** `infra/docker/restore-mssql.Dockerfile` (about 2.5 GB) is built on `mcr.microsoft.com/mssql/server:2025-latest`
  (Ubuntu 24.04). It uses that image's Python 3.12 and its ODBC Driver 18, so the virtualenv is built against the
  same interpreter. It adds SqlPackage 170.6.60 (self-contained .NET 10), pinned by URL and SHA-256. It runs the
  `parse_sandbox` server with one parser, `mssql` (`DCS_SANDBOX_REGISTRY=restore_runner.mssql_registry:registry`).
- **SQL Server 2025.** The newest version restores backups from the most versions, and 2025 Express holds **50 GB**
  of data per database (Express 2022 held 10 GB, the figure in plan D5). `MSSQL_PID=Express` is set in code, not in
  configuration, so a deployment cannot silently switch to an edition whose licence forbids this use.
- **Same isolation as `parse-sandbox`.** No network, uid 10001 (the image's own `mssql` user), read-only root, no
  capabilities, no privilege gain, memory, PID and CPU caps, one job per container start (`DCS_SANDBOX_ONE_JOB`).
  - `sqlservr` carries the file capability `cap_net_bind_service`. With every capability dropped, the kernel refuses
    to run it, so the image removes it: port 1433 needs none.
  - SQL Server reserves far more address space than it uses: it crashes under a 4 GB `RLIMIT_AS` and starts at
    16 GB. The sandbox sets `DCS_SANDBOX_JOB_MEMORY_MB=32768`; the container's `mem_limit` (6 GB) caps real memory,
    with SQL Server capped at 2 GB (Express's buffer pool stops at 1,410 MB anyway) and SqlPackage's .NET heap at
    2 GB.
  - The system databases live on a 1 GB tmpfs at `/var/opt/mssql`, fresh at every container start. The restored
    database's files are written to the job directory on the scratch volume.
  - The server listens on 127.0.0.1 only. The container has a loopback interface and nothing else.
- **Queue `restore-mssql`**, served by `parse_worker.restore_worker restore-mssql` (the T5a worker, which now takes
  its queue from the command line) beside one sandbox, one backup at a time. `MssqlRoute` in the main registry
  sends sniffed `mssql-bak` and `bacpac` files there. The sniffer now also knows `MSSQLBAK`, the header of SQL Server
  2025's compressed and encrypted backups (uncompressed ones start with MTF's `TAPE`). Archives hand members to
  this queue like any other (ADR-0034 §5).

### 2. Restoring without running the backup's code with more rights than it had
- **Logins.** `sa` has a random password for this job only. Before anything of the file is read, it creates
  `restorer`, a login in `dbcreator` and nothing else.
- **`.bak`.** As `restorer`:
  - `RESTORE HEADERONLY` picks the newest full database backup in the file (a file can hold several backup sets).
    A file holding only transaction log or differential backups is `UNSUPPORTED_FORMAT`; an encrypted backup is
    `ENCRYPTED_FILE`.
  - `RESTORE FILELISTONLY` gives each file's size; checked before anything is written (§3).
  - `RESTORE DATABASE [restore]`, every file moved into the job directory under our own names.
- **`.bacpac`.** Its table data is measured in the ZIP directory before the server starts (§3). SqlPackage then runs
  `Import` as `restorer`.
- **Ownership.** A database restored by a login that is not `sysadmin` lists that login as owner, but the restored
  `dbo` user keeps the original owner's SID, so the login cannot open it. `sa` runs `ALTER AUTHORIZATION ON
  DATABASE::[restore] TO [restorer]` from `master`. A test shows that no database DDL trigger fires for it. This
  is the only statement `sa` runs after the restore.
- **What SQL Server does on its own.** A restore sets `TRUSTWORTHY` off, so the database's own principals reach
  nothing outside it. Service Broker comes back disabled even when the source had it on, so no activation
  procedure starts. CLR, `xp_cmdshell`, OLE automation and ad hoc distributed queries are off by default on a fresh
  server, and nothing turns them on.
- **Everything after runs as `restorer`** (now the database's `dbo`):
  - The database is set to `MULTI_USER`.
  - Row-level security policies are turned off; otherwise they would hide rows from the export, `dbo` included.
    A policy that cannot be turned off leaves a warning on every table: "rows they hide are missing".
  - Dynamic data masking does not apply: `dbo` holds `UNMASK`.
  - A DDL trigger in the backup fires for these statements, as `restorer`. The test backup's trigger records
    `restorer` and nothing else.
- **Failures** are told apart by SQL Server's error numbers, never its messages, which quote the backup's own
  names:

  | Errors | Meaning | Reason code |
  |---|---|---|
  | 1827, 1101, 1105, 3257, 5149, 9002 | the licensed size, or the disk | `DATABASE_TOO_LARGE` |
  | 33111, 3279 | TDE certificate, media password | `ENCRYPTED_FILE` |
  | 3169 | made by a newer version | `UNSUPPORTED_FORMAT` |
  | 3132 | one stripe of several | `UNSUPPORTED_FORMAT` |
  | 905, 909, 932, 1844, 5591 | a feature Express on Linux lacks, such as FILESTREAM | `UNSUPPORTED_FORMAT` |
  | anything else | | `CORRUPT_FILE` with the error number |

  For a `.bacpac`, SqlPackage's output is scanned for `Msg N`. An import failure without one is
  `UNSUPPORTED_FORMAT`, so a person looks at it.

### 3. Too large: `DATABASE_TOO_LARGE`, and the concierge queue
- **Refused before writing:**
  - more than 50 GB of data files (Express's limit; log files do not count);
  - data plus log files that would leave less than 1 GB free on the scratch volume;
  - any file larger than the sandbox may write (`RLIMIT_FSIZE`, 64 GB).
- **`.bacpac`:** table data over 50 GB, or twice the data over the free disk (the package plus the database it
  becomes).
- **New reason code** `DATABASE_TOO_LARGE`, shown to the customer as "Database too large to restore automatically".
- **Concierge.** `concierge.py` now opens cases of two kinds:
  - `unsupported_format`;
  - `database_too_large`, grouped per organisation and format the same way. Archive members are counted in
    `ArchiveOutcome.too_large`, which replays as empty for runs recorded before it.
- **50 GB is not a panel setting.** It is the edition's own limit, which SQL Server enforces anyway. The check
  only fails faster, with a clear message.

### 4. What is read
- **Tables.** Every user table (`sys.tables`, not shipped by Microsoft, not external, not a FileTable) becomes a
  dataset:
  - `customers` in `dbo`, `sales.orders` in any other schema;
  - locator `{schema, table}`;
  - empty tables too;
  - no table at all is `NO_TABLES_FOUND`.
- **Columns.**
  - Graph tables' internal columns and sparse column sets are left out; the sparse columns themselves are read.
  - **Computed columns that are not persisted are not read.** They hold no data, and reading one runs its
    expression, which may call the backup's own functions or fail (the test has one that divides by zero). The
    table carries a warning saying how many were left out. Persisted ones are stored data and are read.
- **Values** are the server's own text (plan D8):

  | Type | As text |
  |---|---|
  | decimal, money (4 places) | exact |
  | dates | ISO 8601 (style 126; `date` style 23) |
  | binary and rowversion | `0x…` |
  | geography / geometry | WKT with Z and M (`AsTextZM`) |
  | hierarchyid | `/1/2/` |
  | `sql_variant` | by the type it holds |
  | CLR types the backup brought | their bytes |
  | float / real | fetched as numbers, written in their shortest exact form (`0.1`, not `1.0000000000000001e-001`) |

- **Declared types**, with length and precision, are Bronze metadata. Rows are located `row=N`.

## Consequences
- SQL Server backups and `.bacpac` exports ingest like any other file: compressed, appended and upgraded from
  older versions alike. A backup Express cannot hold reaches a person, never a silent failure.
- **Licences.** Running the image accepts Microsoft's SQL Server Express and SqlPackage licence terms. The fixtures
  in the integration test are made by a Developer-edition server, which the Developer licence allows for testing.
  Production never runs one. pyodbc is MIT-0; ODBC Driver 18 ships in Microsoft's image.
- **x86-64 only.** Microsoft publishes no Arm SQL Server image, so Apple-silicon machines run it under emulation.
- **Cost.** The image is about 2.5 GB. Each job starts a server (10 to 25 s on first start) and the container
  restarts after it.
- **Not covered yet:**
  - **T-SQL scripts** (SSMS "Generate Scripts" output) are still `UNSUPPORTED_FORMAT` and reach the concierge queue.
    Running them needs `sqlcmd -X` and routing by dialect at sniff time (open question P1-Q10).
  - **Striped backups** (one backup across several files) need every stripe in one job.
  - **FILESTREAM** data is not supported on Linux.
  - **TDE databases** need their certificate.
  - All four go to quarantine with their reason.
- **pyodbc in mypy.** It ships `pyodbc.pyi` without `py.typed` (a single module cannot carry one), so it joins the
  `ignore_missing_imports` list.
