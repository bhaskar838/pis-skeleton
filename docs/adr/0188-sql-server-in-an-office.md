# ADR-0188: SQL Server in an office
- Status: Accepted (P5-T5b5). Builds on ADR-0177 (how the agent reads a database), ADR-0178 (such a database as a
  source), ADR-0186 (how DCS's own connector reads SQL Server) and ADR-0187 (Oracle in an office)
- Date: 2026-12-25
- Spec references: §5.8 (databases), §5.9 (Bridge adapters: `sql`); Phase 5 plan D2, D10; P5-Q8

## Context
Most business software sold for Windows keeps its data in a SQL Server beside it: often the free Express edition, on
the office's own computer, installed by the software and named by it. It answers on a port that changes at every start.
Many are releases Microsoft stopped looking after years ago. DCS's own connector begins with 2012 and never reaches such
a server at all, so this is the agent's work, and the engine most offices will ask it for.

## Decision

### 1. The driver
`microsoft/go-mssqldb` (BSD-3-Clause, all Go, by Microsoft), beneath `database/sql`. Nothing is installed beside the
agent. Microsoft's ODBC driver, which DCS's connector uses, would have to be.

What the agent puts around it:
- **Every connection is the agent's** (`mssqlDialer`, `internal/lan`): to addresses of the office only, also where a
  server sends a sign-in on, as the listener of an availability group does. The driver follows that without end; here
  it ends after eight addresses.
- **The sign-in has its time.** The driver waits for a server's first answers for ever. After 2 × the dialling time the
  agent hangs up.
- **None of its words leave.** An error becomes SQL Server's number or one of ours; the driver's may hold a value.
- **No other database than the one named.** Where there is none of that name, SQL Server signs the user in to their usual
  one and says so (error 4063). The driver takes that for a refusal, so nothing of the other is read, and the owner is
  told that the database cannot be reached. (Seen on the first real server.)

### 2. Reaching the database
The owner types the server as Microsoft's own programs show it: `PC`, `PC\SQLEXPRESS`, `PC,1433`, `.` or `(local)`.
An instance with a name is asked for at the computer's SQL Server Browser (UDP 1434, through the same dialer), unless a
port is given too, which then decides.

A user written `OFFICE\name` signs in with that Windows account: the server gets no password, not even an encrypted one.
Any other user is SQL Server's own.

**A new SQL Server Express answers no program over TCP/IP**, not even on its own computer, until its owner turns that
on; and an instance is found by its name only while the Browser runs. The agent cannot do either. Its page says what to
open and what to enable, beside a SQL Server that does not answer; S-07 sends the owner to that page.

**The line is always encrypted** (P5-Q8), with whatever certificate the server shows. A server that answers it has no
encryption is told nothing. Three things of old servers follow from "always":
- They make certificates for themselves whose numbers may be negative, which Go refuses. The program is built to read
  them (`//go:debug x509negativeserial=1` in `cmd/dcs-bridge/main.go`; in this repository's workspace the same setting
  in `go.mod` has no effect).
- They speak TLS 1.0 and old ciphers. The agent accepts these here and nowhere else.
- SQL Server 2008 and 2008 R2 cannot take an encrypted sign-in from this driver before 2008 SP3 with its third
  cumulative update, or 2008 R2 SP2. Such a server has to be updated. The alternative was a password in the clear.

### 3. A session that can only read
SQL Server has no transaction that only reads. As in the connector (ADR-0186 §3), the user's rights are the first
guard, and the session is the second:
- The agent sends its `SELECT`s, and one line of settings when it begins. No statement comes from a job (ADR-0177 §2).
- All of it is one transaction that is never committed.
- The owner's programs come first: `LOCK_TIMEOUT` ends a wait for their locks, `DEADLOCK_PRIORITY LOW` has the agent
  give way, `READ COMMITTED` holds no lock once a row is read.

`TEXTSIZE` has the server cut a value at twice the job's limit, so a scanned paper never fills the computer's memory.
What was cut is left out and counted.

### 4. The same values as the connector's
What each type is asked for as, and how it goes back, is the connector's, checked by `contracts/examples/bridge/
mssql_plans.json`: written by the connector's tests, compared by the agent's. The catalogue's queries are in it too.
- A key goes back in its column's own type and collation. A `varchar` bound as the driver sends text would be compared
  by other rules than it is ordered by, and pages would leave rows out.
- A small decimal is bound in plain digits: `1E-7` is no decimal to SQL Server.
- An old `datetime` is bound with no more digits than it reads.

### 5. Changes by `rowversion`
As in ADR-0186 §4: rows are read below `MIN_ACTIVE_ROWVERSION()` only, asked in a statement of its own before the rows.
A change that is still under way is read by a later job, instead of being passed by for good. DCS's side keeps the
version as text and sends it back as it came; nothing is taken off it, as the lookback is off a time.

### 6. Older releases
What only newer servers say of a column is asked for only where the server's own catalogue has it (ADR-0186 §5). The
agent asks one thing more: SQL Server 2005 has no index of some rows only (`has_filter`).

### 7. What the engines share
Oracle and SQL Server stand on `database/sql`, and MySQL, Oracle and SQL Server each read their own catalogue. What was
written twice is now written once: `pooled.go` (a session of one connection, a time limit on each statement or row) and
`catalogued.go` (columns, indexes and references from a catalogue's rows).

## Alternatives considered
- **SQL Server's ODBC driver** (ADR-0179): works today where it is installed, on Windows. This asks for nothing.
- **Trying without encryption when an old server fails:** one wrong answer on the line would be enough to be told the
  password.
- **Snapshot isolation for one moment of a whole table:** the owner would have to turn it on, and it costs the server.
- **Shared memory**, the one protocol a new SQL Server Express answers in: only from the same computer, and the driver
  has it on Windows alone. The owner turns TCP/IP on (§2).

## Tests
- `internal/database/mssql_test.go`: the plans, values both ways, how a server is named, reasons, the bound of row
  versions, an odd certificate over TLS 1.0, and stand-ins that say nothing or have no encryption.
- `tests/bridge/test_mssql_databases.py`: on a real SQL Server 2025, every table, key, column and value as the connector
  reads them; keys gone on with a few rows a job; a change under way while others finish; what must never work;
  signing in. Microsoft has no SQL Server for ARM, so these six run on CI's x86 machine alone.
- The same file on a stand-in (`connectors/mssql/tests/tds_server.py`), everywhere: both readers on one server value by
  value, a server of 2005's catalogue, refused sign-ins, Windows accounts, a server that sends the agent elsewhere, to
  the internet or round and round, an instance found by its name, a slow server.

## Consequences
- S-07 and the router offer SQL Server in an office (`BRIDGE_ENGINES`). With it the agent reads every engine of the
  plan.
- The driver tells the server the computer's network address (MAC) and the agent's process number, as every client of
  SQL Server does. They stay in the office.
- **Not tried:** any real server but 2025; a real Windows domain, for which only the stand-in was signed in to; a
  Windows password with letters beyond ASCII, which the driver may measure wrongly; an availability group.
- On SQL Server 2005 a table with a `sql_variant` column fails (`datetime2` is unknown there): that table alone, and its
  owner reads that the database had a problem.
