# ADR-0187: Oracle in an office
- Status: Accepted (P5-T5b4). Builds on ADR-0177 (how the agent reads a database), ADR-0178 (such a database as a
  source), ADR-0184 (the first engines after PostgreSQL) and ADR-0185 (how DCS's own connector reads Oracle)
- Date: 2026-12-25
- Spec references: §5.8 (databases), §5.9 (Bridge adapters: `sql`); Phase 5 plan D2, D10; P5-Q8

## Context
An Oracle that a distributor or a hospital runs often stands in its own server room, on no network DCS can reach. Some
are older than what DCS's own connector speaks to, which begins with 12.1. So the agent has to read releases DCS itself
cannot.

## Decision

### 1. The driver
`sijms/go-ora` (MIT, all Go), beneath `database/sql`: none of Oracle's own client is needed on the office's computer.
Used directly, because `database/sql` hides what is wanted here: when rows are fetched, and how a transaction ends.

It is written for programs that trust their server, so the agent stands between the two:
- **The line is the agent's** (`line`, `wire`). Every connection is made by `internal/lan`, to addresses of the office
  only, also where a listener sends the driver on (a cluster does); eight addresses at most.
- **Each answer has its time.** The driver sets none, and waits for a silent server without end.
- **The first answer is looked at** before the driver sees it. The driver takes whatever answers for a listener, and the
  length of the answer from its first bytes.
- **A panic is an error.** The driver panics where an answer is not as the protocol has it.
- **None of its words leave.** An error becomes Oracle's number or one of ours; the driver's may hold a value.

### 2. Reaching the database
By the name its owner gives, first as a service and then as a SID, which is what older software calls it. A port where
no listener answers in the plain protocol is tried with TLS, unchecked (P5-Q8). Oracle's own encryption is used where
the server asks for it. What Oracle is told about the computer is the word `dcs-bridge`, not its name or its user.

The form gains a field: **the schema**, for a user who reads somebody else's tables, as DCS's own snippet makes one.
Empty is the user's own. It is the owner's setting, kept on the computer; a job cannot name another.

### 3. A session that can only read
- `SET TRANSACTION READ ONLY` for each query. Oracle refuses changes to rows in it, an administrator's too.
- From 23ai also `ALTER SESSION SET READ_ONLY = TRUE`, which refuses what that lets through: a `CREATE TABLE`, or a view
  whose function writes in a transaction of its own.
- The agent sends nothing but its `SELECT`s and these words. No statement comes from a job (ADR-0177 §2).

A transaction a page, as the connector has it (ADR-0185 §6): a long read never meets "snapshot too old". The driver ends
it: the statement `ROLLBACK` is refused in a session that may only read (ORA-28193).

### 4. The same values as the connector's
What each is asked for as, and how it goes back, is the connector's, checked by `contracts/examples/bridge/
oracle_plans.json`: the statements of a table with every type, written by the connector's tests and compared by the
agent's. On a real server every value is compared.

- **Dates** are asked for as text, for their years before 1 and their nanoseconds.
- **Numbers** come as their digits. A bound number goes as its digits too, and Oracle makes the text a number, never the
  column a text.
- **JSON** is asked for as the server's own text (`JSON_SERIALIZE`), by DCS's connector too now: each driver reads the
  stored form in a way of its own.

### 5. Large values stay where they are
The driver holds a whole answer in memory, large values included, and an answer may be 1,000 rows. A table of scanned
papers would fill the memory of the office's computer. So:
- **A value above the job's limit is not sent at all.** Oracle is asked for it with a `CASE` that gives a fixed sentence
  in its place, which is then counted and kept as null, as any value too large is. The length is counted in characters,
  or for binary in bytes, so a text of other scripts may still come and be left out here.
- **Rows are fewer at a time** where a table has such columns: as many as come to 32 MiB at the limit. The driver is
  told that number when it connects, so the session is opened again once for such a table.

DCS's connector had the same weakness and does the first of the two now: papers above the limit no longer cross the
line to be thrown away.

A `LONG`, the type before `CLOB`, cannot stand in an expression. It is read whole.

### 6. Releases before 12c
They have no `FETCH FIRST`. The agent writes `SELECT * FROM (…) WHERE ROWNUM <= n` around the ordered query: the same
rows. The server's release is read when it answers. The tests read every table both ways, on a server that knows both.

### 7. A fault found in DCS's connector
A `BINARY_FLOAT` in a key was sent back as an eight-byte number. 0.1 of four bytes is not 0.1 of eight, so a page could
begin again at the row it ended with, or after rows never read. It goes back as four bytes now. No client has used this
connector yet.

## Alternatives considered
- **`godror`**, Oracle's own driver for Go: needs cgo and Oracle's client on every computer.
- **An ODBC driver of Oracle's** (ADR-0179): works today where an owner has one installed. This asks for nothing.
- **`database/sql` over go-ora:** §1.
- **Reading large values in pieces:** the driver can, one trip to the server for each value. A thousand small notes
  would take a thousand trips.

## Tests
- `internal/database/oracle_test.go`: the plans, values both ways, names, how many rows at a time, reasons, and stand-in
  listeners: a silent one, another program, one that sends the agent on for ever, one that sends it to the internet.
- `tests/bridge/test_oracle_databases.py` (integration, Oracle Database Free 23.26): every table, key, column and value
  as the connector reads them, by `FETCH FIRST` and by `ROWNUM`; keys of eight columns gone on with a few rows a job;
  what must never work, as an administrator too; passwords, a schema, a SID, a listener with TLS alone.
- `connectors/oracle/tests`: a key of four-byte numbers, papers above the limit.

## Consequences
- S-07 and the router offer Oracle in an office (`BRIDGE_ENGINES`).
- **Not tried:** a server older than 23ai, for which the statements of §6 are proven and the sign-in is the driver's
  word; a cluster; a server that demands Oracle's own encryption; TLS made by Oracle's listener itself (the tests put it
  in front of one).
- A table that was made, or emptied with `TRUNCATE`, in the moment before it is read is refused by Oracle in a read-only
  transaction (ORA-01466). The owner reads that the database had a problem, and the next sync reads the table.
  (Since ADR-0192 both readers begin again a second later, and read it.)
- DCS's connector still holds a page of 1,000 rows in memory whatever they weigh. With values of a megabyte that is too
  much for a worker many clients share: P5-T1g (done: ADR-0190).
