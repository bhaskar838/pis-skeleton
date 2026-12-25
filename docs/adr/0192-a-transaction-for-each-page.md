# ADR-0192: A transaction for each page of a table
- Status: Accepted (P5-T12). Amends ADR-0152 §3, ADR-0153 §2, ADR-0177 §3, ADR-0179 and ADR-0184 §4
- Date: 2026-12-25
- Spec references: §5.6 (databases), §14 (Phase 5: a table of ten million rows, "without degrading the source")

## Context
P5-T12 read a table of ten million rows while its owner's programs went on changing it, and nothing waited: a reader
stops no writer. But the whole read, five and a half minutes, was one transaction, in both of DCS's readers, and in
PostgreSQL, MySQL and MariaDB a transaction holds every table it has read until it ends. An owner whose software is
updated in those minutes gives a table a new column: that waits for DCS to be done, and **every program that asks for the
table after it waits behind it**. A shop would stand still until DCS had read its last page.

In the agent it could be hours: between two pages a job rests while the office is open, and its session, with its
transaction, was kept for the rest's whole length and only given up afterwards. An open transaction also keeps
PostgreSQL from cleaning up rows that were changed since it began.

Oracle's connector already began a transaction for each page, for a reason of its own (ORA-01555). Nothing is lost by
it: a page is a statement of its own that goes on from a key, not from a moment, and two pages of a long read were never
of the same moment at `READ COMMITTED`.

## Decision
### 1. The transaction ends as soon as a page is read
Before anything is done with its rows, and before a rest. The next page begins another, read-only as the first was and
with the same limits. A page is at most 64 MiB, and takes a second or two: that is how long an owner waits at the most.
A table is held for no longer than one page.

| Reader | How |
|---|---|
| The connectors | `DatabaseConnector.release` rolls back after a page; `between_pages` runs the engine's `begin` before the next |
| PostgreSQL's | its settings hold for a transaction (a pooler may change the session): `begin` sends them as one question, for a server far away is asked it once a page |
| Oracle's | begins the next when it is about to read, not sooner: §3 |
| The agent | `session.release`, before a page goes to the spool. One that fails is hung up, and the next page signs in again. After a table's last page the session is over |
| ODBC (`internal/odbc`) | the helper ends the driver's transaction with each answer; a driver without transactions has none |

SQL Server's readers hold no table between two statements as it is.

### 2. A table without a key is still read in one statement
There is no place in it to go on from. Altering it waits until DCS has read it, which for a table at the panel's limit
(`wheels.db_max_rows`, ten million) is minutes. An owner who names columns that tell its rows apart ends that.

### 3. Oracle refuses a table altered in the same second
A transaction that only reads sees the database as it was when it began. Its times are whole seconds: of a table that was
altered, or emptied, in the second the transaction began in, Oracle cannot tell, and answers ORA-01466. Both readers now
wait 1.1 seconds, begin another and ask again, once. Until now the read failed, and the next sync read the table.

### 4. It is in the contract
The suite each engine's tests call has a case `alter`: while a page's rows are worked on, the owner gives the table a
column and takes it away again, and waits five seconds at the most; and every row is read all the same. An engine whose
fixture does not say how its owner does that fails.

## Consequences
- A table altered while it is read is read on by the columns it had when the read began. One that lost a column DCS asks
  for ends the read with a reason, as before, and the next sync looks at the table afresh.
- A page costs one or two questions more. Of ten million rows in 200 pages, to a server 100 ms away, that is under a
  minute.

## Tests
- `packages/py/dcs_connector_sdk/tests`: when a transaction begins and ends; the suite finds a connector that holds the
  table, a fixture that does not say how it is altered, and rows lost by it.
- `connectors/{postgres,mysql,mariadb,oracle,mssql}/tests` (integration): the contract, `alter` included.
- `tests/bridge/test_{databases,mysql_databases,oracle_databases,mssql_databases,odbc_databases}.py`: the agent rests after
  its first page, and the owner alters the table. Without `release`, and without §3, each of those that ran on the build
  server failed.
- `connectors/postgres/tests/test_large_table.py` watches the longest transaction as the table's owner would see it.
