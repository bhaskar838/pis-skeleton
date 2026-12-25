# ADR-0189: ODBC data sources on Linux
- Status: Accepted (P5-T5c3). Builds on ADR-0179 (Access files and ODBC data sources at the Bridge) and ADR-0183 (the
  installers). Corrects ADR-0179 §5 for unique indexes
- Date: 2026-12-25
- Spec references: §5.9 (Bridge adapters: `odbc`); Phase 5 plan D6

## Context
Some offices keep their business software's database on a Linux server, and some of those databases have no reader of
the agent's own: Firebird, Informix, Db2, SAP SQL Anywhere, or a vendor's own. Their makers give an ODBC driver. On
Linux a driver is a shared library in C, and unixODBC is what programs load drivers with. The agent is built without
cgo, so one program runs on every Linux; such a program cannot load a C library. On Windows this needed no cgo, because
Go can call Windows' libraries itself (ADR-0179 §2).

## Decision

### 1. cgo in a small program apart, which the agent carries
`cmd/dcs-bridge-odbc`, the program that 32-bit drivers run in on Windows, is built for Linux with cgo. The agent stays
without it and carries this program inside itself (tag `odbcunix`), as the agent for Windows carries its own: one file,
one signature, one update. It is written into the agent's folder, compared with what the agent carries before every
start, and started by `internal/update/start.go` alone. An owner who has no data source never starts it.

- **It loads what is there.** The driver manager is found when the program runs (`dlopen` of `libodbc.so.2`), not when
  it is built. So the packages only suggest unixODBC, and nothing of it is shipped with DCS Bridge.
- **It needs glibc 2.34 or later:** Ubuntu 22.04, Debian 12, Red Hat 9 and what came after them. `scripts/go.sh odbc`
  refuses to build one that needs more. On an older system, or one without glibc, the program does not start; the agent
  reads everything else there, and for a data source says `DRIVER_MISSING`, with the true reason in its log.
- **A release needs a Linux computer per processor**, x64 and arm64: `scripts/go.sh odbc` builds the program for the
  computer it runs on, and `agent` takes both from `DCS_BRIDGE_ODBC`. A release without one is refused, so that nobody
  finds out from a client (docs/runbooks/bridge-release.md).

The driver manager's functions are those of Windows by the same names, so the questions, the limits and the values are
one code for both systems (`manager.go`, `questions.go`).

### 2. The data sources of the computer
The page offers what is set up for the whole computer in unixODBC's `odbc.ini` (`/etc/odbc.ini`, or where the system
has it), by name and driver. One in a person's own `.odbc.ini` is not offered, as Windows' *User DSN* is not. As on
Windows there is no field for a connection string.

There is no Access file on Linux: no driver reads one while its software writes it. A closed one goes through a watched
folder (ADR-0168) or an upload.

The page also says that PostgreSQL, MySQL, MariaDB, SQL Server and Oracle are better read without a driver, by the
agent's own readers (ADR-0177).

### 3. What real drivers taught
Tried here on unixODBC with SQLite's driver and both of PostgreSQL's. Three of these change Windows too:

- **A unique index may not be one.** PostgreSQL's driver says of an index that it is unique and not that it is of some
  of the rows only. ADR-0179 took an index for a key as the driver told it; two rows with one key would then be read as
  one, where a page ends between them. Now such an index is still proposed as the key, but for every system other than
  Access (which has no such index) the agent asks the data first, before each whole read. A key that repeats ends the
  job as `KEY_NOT_UNIQUE`.
- **A driver without Unicode** refuses text of two bytes a letter, in a value of the next page as in an answer. The
  agent then says it in the system's own code page. A letter that has no place there ends the job, as another text would
  be compared.
- **A materialised view** is a view, by PostgreSQL's own word for it (`MATVIEW`).
- unixODBC says that a driver's file is not there with a warning's code (`01000`); PostgreSQL's driver ends a statement
  that took too long with its own (`57014`), and has one code for a refused password and a server that does not answer.
  The words for that state name both.

### 4. What a driver itself changes
A driver decides what a value is, and the agent passes it on: PostgreSQL's gives a time of day without its fraction, a
moment without its zone, a yes or no as `1` or `0`, and a date that never ends as **today's**. Nothing in its answer
tells the last one from a real date. It is one more reason for §2's last words.

### 5. The service's own limits
systemd keeps the agent from writing anywhere but its two folders, from `/tmp` of others, and from more than 512 MiB of
memory (ADR-0183). A driver runs within the same limits. What has to write beside its database, or reads a license from
somebody's home, may need a line of its owner's in `systemctl edit dcs-bridge`.

## Alternatives considered
- **The whole agent with cgo:** a build per processor and per glibc for what few owners use, and a crash of a driver
  would be the agent's.
- **Calling C without cgo** (`purego`): one build for all, with assembler of somebody else's between Go's stacks and
  C's, in the program that holds a business's passwords.
- **unixODBC's own `isql`:** a program of somebody else's to start, which ADR-0169 forbids, and rows as text without
  types.
- **Go's drivers for Firebird, Informix ...:** right where many offices ask for one engine; ADR-0177's `engine` is where
  it would go.

## Tests
- `internal/odbc`: the list of data sources, with comments, odd names and a file that is none.
- `internal/database/odbc_linux_test.go`: SQLite's driver in a process of its own: every type, Hindi and emoji, values
  larger than the limit, going on where a job stopped, a wrong driver, a computer without data sources.
- `tests/bridge/test_odbc_databases.py`: a PostgreSQL through both of its drivers, against what DCS's own connector
  reads of the same tables, value by value; keys in Hindi; a partial index; rights; a view that writes.
- `internal/installed`: the installed service, within systemd's limits, opens a data source with the program it carries,
  before and after an update; on Windows an Access file with the 32-bit driver.
  Removing it showed two things it left: a list of data sources unixODBC makes in the home of whoever has none (it is
  told there is one now, an empty one), and the folder of the carried program, on Windows too since ADR-0179.
- Skipped where a computer has no drivers; CI and the build server have them (`DCS_TEST_ODBC`).

## Consequences
- Firebird's, Informix's, Db2's and other vendors' drivers are read by the rules of ODBC and are not tried yet
  (`docs/OPEN_QUESTIONS.md` P5-Q15).
- Whoever releases needs access to a Linux on arm64 as well: the build server is one, and CI's machines are x64.
