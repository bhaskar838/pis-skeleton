# ADR-0184: MySQL and MariaDB in an office
- Status: Accepted (P5-T5b3). Builds on ADR-0177 (how the agent reads a database), ADR-0178 (such a database as a
  source) and ADR-0171 (how DCS's own connector reads these two)
- Date: 2026-12-25
- Spec references: §5.8 (databases), §5.9 (Bridge adapters: `sql`); Phase 5 plan D2, D10; P5-Q8

## Context
Billing, hospital and school software in India often keeps its data in a MySQL beside it, some of them installed ten
years ago and never touched since. The agent speaks to PostgreSQL so far. ADR-0177 names the other drivers; this is the
first of them.

## Decision

### 1. One reader for both
`internal/database/mysql.go`, with an engine for each name in the owner's list. What differs is asked of the server, as
in DCS's own connector: an owner who takes one for the other still gets a database that is read.

What it finds comes from four queries of `information_schema`, the connector's own (ADR-0171 §3): a sequence and a
`VECTOR` column are left out, an index over an expression is no key.

### 2. The driver
`go-sql-driver/mysql` (MPL-2.0, all Go) through `database/sql`. MPL-2.0 asks that whoever gets the program is told where
the driver's source is, and that changes to its files stay open. The agent ships it unchanged and says so in its notices
(ADR-0183 §5). The founder allowed the licence on 2026-12-25; `scripts/go.sh licences` takes it from now on, and a
second module under it is a question for them again.

Its log is turned off: it writes server's words to the program's output. It never sends the password itself over a line
that is not encrypted; a server that insists is `UNAUTHORIZED`.

### 3. How a value is written into a statement
The driver would send values apart from the statement, as text, and MySQL compares a text with an exact number as if
both were floating-point ones. Pages of a table whose key is `decimal(38, 10)`, or a `bigint` above 2^53, would lose
rows or read them twice. So the agent writes the values itself, and in a way that leaves nothing to escape:

- **a number** as a number, once it is seen to be nothing but digits, a sign and a point;
- **anything else** as the hexadecimal digits of its bytes (`_utf8mb4 x'...'`, or `x'...'` for binary). No quote,
  backslash or word of a value ever stands in a statement, whatever mode the server is in.

ADR-0177 §2 said that a value is bound and never written. For these two engines this replaces it; what it protects is
the same, and a test sends the connector's hostile keys both ways.

An `ENUM` or `SET` in a key is ordered and compared as its text, as the connector does: MySQL orders one by its place in
the declaration and compares it as text, which skips rows.

### 4. The session
`START TRANSACTION READ ONLY` at `READ COMMITTED`, never committed and one a page (ADR-0192), with the job's limits for a
statement and a lock, UTC, and a mode that lets a date of zeros still be compared. A view whose reading writes is refused
by the server, the administrator's too.

- **Old servers** (before MySQL 5.6 and MariaDB 10.0) have no transaction that only reads. They get one that is never
  committed, in which the agent sends nothing but its `SELECT`s. A limit a server does not know is left out: the agent
  counts the time itself as well.
- **TLS** where the server has it, unchecked (P5-Q8). Servers of 2012 speak TLS 1.0 with ciphers Go leaves out by
  itself: here they are allowed, since the choice is that or no encryption at all. When TLS fails, the agent signs in
  without.
- **A table without a key** is one statement whose rows the spool may take slowly. The server counts that time in, so
  this statement may take as long as a session may be quiet (30 minutes); the agent waits for each row as long as for a
  statement.

### 5. A column the database moves by itself
`ON UPDATE CURRENT_TIMESTAMP` is the surest sign of a change, and DCS offers such a column first when it reads the
database itself (ADR-0152 §5). The protocol gains `FoundColumn.moved` for it, which SQL Server's `rowversion` will use
too. An addition, in a version 1 that is not released: its minor version stays 0 (ADR-0157 §5).

### 6. SQL Server and Oracle come after DCS's own connectors for them
What holds the agent's reader to be right is the comparison with DCS's connector on a real server, value by value. Those
two connectors are P5-T1d. So P5-T5b3 is split: this, and b4 for the two.

## Alternatives considered
- **Prepared statements with typed parameters:** the driver has no type for an exact number, and rows come back in a
  binary form in which a `FLOAT` has other digits than in the text DCS's connector reads.
- **Casting each bound text to its column's type:** `CAST(? AS DECIMAL(38, 10))` for each: it works for numbers only,
  and its precision has to be right for each column.
- **The driver's own `InterpolateParams`:** escapes text into quotes, knows no exact number, and gives up when a name
  holds a question mark.
- **Another driver** (`go-mysql-org/go-mysql`, MIT): a replication client first, with many more libraries.

## Tests
- `internal/database/mysql_test.go`: values both ways, a name with `?` in it, reasons, and a stand-in server that says
  it is 5.5, 5.7 or MariaDB 10.11 and breaks off TLS.
- `tests/bridge/test_mysql_databases.py` (integration, MySQL 8.4 and MariaDB 11.8): every table, key, column and value
  as the connector reads them, two rows a page; keys of eight columns gone on with three rows a job; what must never
  work; passwords, `REQUIRE SSL`, a server without TLS.

## Consequences
- S-07, S-08 and the router offer both engines in an office (`BRIDGE_ENGINES`).
- A date of zeros is null, as from the connector, but the agent does not count them: the protocol has no place for it.
- A `FLOAT(M, D)` declared with more digits than a float has keeps those it has.
- No server older than MySQL 8.4 or MariaDB 11.8 was tried for real.
