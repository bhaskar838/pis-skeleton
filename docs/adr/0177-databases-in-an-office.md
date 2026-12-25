# ADR-0177: The Bridge Agent reads databases
- Status: Accepted (P5-T5b1). Builds on ADR-0152 (how DCS reads a database), ADR-0157 (`DiscoverTables`, `ReadTable`),
  ADR-0160 (jobs) and ADR-0161 (the agent). DCS's side of it is P5-T5b2
- Date: 2026-12-25
- Spec references: §5.8 (databases), §5.9 (Bridge adapters: `sql`); Phase 5 plan D2, D10; P5-Q8

## Context
Much business software in India keeps its data in a database server under somebody's desk, which nothing on the internet
can reach and nothing should. DCS reads databases that it can reach itself (ADR-0152): in pages of a key's order, within
limits, never writing. The agent has to read those in an office the same way, or a business that moves from one to the
other would have its records twice: core's IDs are made from a record's key as it is written.

## Decision

### 1. The same reading, written twice and held together
The agent writes its statements itself, in Go. What it may write is fixed by a file that Python makes from the
connectors' own statement builders: `contracts/examples/bridge/read_plans.json`, three tables, every kind of read, four
engines (PostgreSQL, MySQL, SQL Server, Oracle), with each statement's text and the values it binds. The connectors'
tests fail when the file is not what they write (`DCS_UPDATE_GOLDEN=1` writes it again), and the agent's fail when they
do not write the same. Neither side can drift alone.

Values are held together on a real server. `tests/bridge/test_databases.py` has the agent and DCS's own connector read
the same PostgreSQL, and compares every table, key, column and value, types included: 60 columns of what a database can
hold. That test found three faults in DCS's connector, mended here (§7).

### 2. No SQL from DCS
A job names a table and columns, and says how far DCS has read. The agent asks the database what it has, finds the table
and columns among that, and writes the names the database gave, each quoted. A name it does not find is
`TABLE_NOT_FOUND` or `NOT_VALID`. What the job says as a value is bound, never written (for MySQL and MariaDB: written
as a number or in hexadecimal digits, ADR-0184). There is no field for a statement (ADR-0157), and in this package no
function that takes one from a job.

### 3. A session that can only read
Transactions alone, `BEGIN READ ONLY`, with the job's time limits for a statement and a lock, in UTC and with fixed forms
for dates, intervals and bytes; one a page (ADR-0192). None is ever committed. A view that would write is refused by the database, and a test
has one. Postgres' own settings on that computer (`PGSERVICE` and the like) are removed from the agent's environment
before anything is read, so they lead it nowhere.

**Where a database may be:** on this computer or at a private address, checked at the moment of connecting as well as
when the owner types it (`internal/lan`, which Tally's reader uses too). A database on the internet is DCS's to read,
and the page says so.

**TLS** is used when the server has it, without checking its certificate, and a server without it is read all the same
(P5-Q8): inside an office nobody issues certificates for a database, and what the agent sends on goes by its own.

### 4. A page at a time, and out of people's way
- **A page is one statement** and is in memory before it goes to the spool, so the database never waits for the office's
  line. The first asks for 1,000 rows; the next ones for as many as make 16 MiB, at most ten times as many as the one
  before and never more than the job says. A page of large rows ends at 64 MiB, wherever it is, and the next goes on
  after its last row.
- **Between two pages the job may rest** (ADR-0161 §7), for the whole day when the office opens. After five seconds the
  session is closed, and another opened when it goes on: nothing is held in somebody's database while nothing is read.
- **A job ends in good time:** when it has the rows DCS asked for, 2,000 parts, or half its time has gone, for what was
  read still has to go out. It then says where it stopped (`position`), and DCS asks for the rest.
- **A table without a key** has no place to go on from. It is read by one statement, and refused as `TABLE_TOO_LARGE`
  above the job's rows.
- **A key the owner named** is tried first, unless the database itself holds rows to it: `KEY_NOT_UNIQUE` before a row
  is sent.

### 5. What is found
Tables, views and materialised views the user can see, in all schemas but the system's, a partitioned table once. The
protocol gains one field, `FoundColumn.indexed`: reading changes by a column without an index costs the database a whole
read every time, and DCS proposes one that has an index (ADR-0152 §5). It is an addition, and version 1 is not released
yet, so its minor version stays 0 (ADR-0157 §5).

### 6. The driver
`jackc/pgx` 5 (MIT), of which only `pgconn` is used, the protocol itself. Everything goes as text in both directions, so
a value is what the server writes, and the agent turns it into what Python would have made of it. Errors are told apart
by their SQLSTATE; the server's words, which may hold a value, are not logged.

MySQL and MariaDB, SQL Server and Oracle have their statements here, checked. Their drivers (`go-sql-driver/mysql`,
`go-mssqldb`, `go-ora`: all written in Go, no client to install) come with an engine each, and the local page offers
only the engines there are.

### 7. Mended in DCS's own connectors
- **A materialised view** was offered for reading and then never found.
- **A list of a custom type** (`rupees[]`) came back as a list of its letters; it now stays as the server writes it.
- **The time 24:00**, which Postgres has and Python has not, failed the whole table; it now stays as text.

## Alternatives considered
- **DCS sends statements:** one implementation instead of two, and every machine would run what DCS says. ADR-0157 rules
  it out.
- **`database/sql`:** one interface for every engine, and each driver's own idea of a value. The comparison in §1 would
  then hold for none.
- **Read into the spool as rows come:** less memory, and a statement open for as long as the office's line is slow.
- **The engine's own export tools:** a program to find and start; the agent starts none.

## Tests
- `packages/py/dcs_connector_sdk/tests/test_sql_read_plans.py` and `internal/database/statements_test.go`: the fixture,
  from both sides.
- `internal/database`: values of every type, lists fuzzed, pages that grow and end, rests, limits, each refusal.
- `tests/bridge/test_databases.py` (integration, PostgreSQL 16): the comparison; a read that stops and goes on; changes;
  a wrong password, a table not allowed, a view that writes, a statement too slow; TLS.

## Consequences
- P5-T5b2 (ADR-0178) asks for the tables; before it, S-07 shows the database its owner allowed, without *Read this*.
- A document (`jsonb`) goes on as Postgres writes it, while DCS's connector writes it again: the same meaning, not the
  same bytes. Lists of a custom type are lists from the agent and text from DCS. Neither can be a key.
- A row may take 256 MiB of memory at the worst, for one row; a value above the panel's cap is left out and counted.
