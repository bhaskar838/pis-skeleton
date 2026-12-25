# ADR-0153: The Postgres connector and the database contract suite
- Status: Accepted (P5-T1b). Builds on ADR-0152 (Connector Spec v2 and the SDK's database layer), ADR-0149 (the
  contract suite every API connector runs), ADR-0117 (the acquire worker and its egress guard)
- Date: 2026-12-24
- Spec references: §5.6 (direct database connectors, their drivers and safety rules), §8.8 (SSRF), §13 Phase 5;
  Phase 5 plan D1, D2, P5-Q8

## Context
Postgres is the first engine on the database layer and the one the vertical slice loads. It must show that a session
cannot change anything, that awkward values survive, and that TLS cannot be weakened by where the worker runs. The
other engines (P5-T3 on) must prove the same, so what is proved becomes a suite.

## Decision

### 1. Connecting
- **Driver:** psycopg 3 with its bundled libpq (`psycopg[binary]`), through SQLAlchemy's `postgresql+psycopg`.
- **Address:** libpq connects to the address the egress guard checked (`hostaddr`) and verifies TLS against the name
  the owner typed (`host`), so a name that resolves differently later changes nothing.
- **TLS:** `verify-full`, with the CA the owner uploaded, else Mozilla's roots from `certifi`, never the machine's.
  Unverified TLS (`prefer`) only where the worker's target says so, inside an SSH tunnel (P5-Q8). A pinned
  certificate is refused (`tls_failed`): libpq cannot pin one, and quietly checking less is worse than failing. (Since
  ADR-0166 one that signed itself is taken, as the only root trusted, and a CA that signs one server alone may go without
  the name.)
- **Nothing ambient:** client certificates and Kerberos are off, and host, port, database, user, password, timeouts
  and TLS are always given.

### 2. Two guards against writing
1. **The user.** The spec's snippet makes a role that may only read: `SELECT` on a schema's tables, now and later,
   and `default_transaction_read_only`.
2. **The transaction.** Each starts with `SET TRANSACTION READ ONLY` and is rolled back whatever happens; a page of a
   table is one (ADR-0192). An
   owner who gives DCS a user that can write still cannot have DCS write: Postgres refuses the statement, a view
   whose function writes included.

The statement and lock timeouts, and an idle limit of twice the statement timeout after which the server ends a
session DCS lost, are `SET LOCAL`: they hold through a pooler in transaction mode, which refuses startup options,
and leave nothing on a pooled connection.

### 3. Values
Fixed formats (UTC, ISO dates, ISO 8601 intervals), so what is read does not depend on the server's settings. What
Python has no faithful type for keeps the server's text: `infinity` and years outside 1 to 9999, intervals (a month
is not a number of days), ranges and multiranges (`untouched`: past SQLAlchemy's own conversion too), and money.
JSON numbers are read as `Decimal`. A type nothing knows (`point`, `xml`, an extension's) comes as text already.

A cursor column can hold such a value (`infinity` as "never expires"). A highest value that does not read back as
the column's type is never kept as a cursor: the read counts `cursor_unreadable`, and the table is read whole.

### 4. Discovery
Estimates come from `pg_class.reltuples`, never a count. A partition is hidden, since its rows are read through its
parent (`Hints.hidden`, for any engine).

### 5. Reasons
From the error's SQLSTATE: class 28 `unauthorized`; 42501 `forbidden`; 57014 and 55P03 `timed_out`; 3D000
`not_found`; classes 08 and 53, and 57P, `unreachable`; else `vendor_error`. A connection that fails before any
SQLSTATE has only libpq's words, which are matched to a reason and never kept, shown or logged.

### 6. The database contract suite (`dcs_connector_sdk.sql.contract_test`)
`run(connector, fixture, now=...)` returns findings, `[]` when the contract holds: `spec`, `check` (a wrong secret, a
closed port), `discover` (the same twice), `values` (every table reads, scalars only), `pages`, `resume`,
`increment`, `guards` (create, insert, update and delete refused, as the read-only user and as one that can write)
and `no_secret_logged`. A database has no cassettes, so each engine's tests run it against the real engine in a
container, with a `Fixture` naming the user the snippet made, one table with a key and a cursor, and a way to move
that cursor. `sql/testing.py` holds a SQLite connector and database for the layer's own tests.
`tests/connector_contract` checks that every database connector's tests call it.

### 7. Shipping
Database connectors have their own entry-point group, `dcs.database_connectors`: they are not `RestConnector`s, and
the acquire worker refuses anything else in `dcs.connectors`. P5-T2a gives the worker the second group; until then
the package is in the image and unused. import-linter keeps each to the SDK, its driver and SQLAlchemy. The nightly
live job leaves databases out: there is no vendor to call.

## Consequences
- An engine is a package: a spec, a driver's connection, its read-only transaction, its reasons and types; the suite
  says when it is done.
- A public server whose certificate comes from a private CA needs that CA uploaded; one without TLS needs the SSH
  tunnel or the Bridge.
- Integration tests of `connectors/*` run on CI and the build server (`-m integration`); the unit tests keep the 95%
  floor without a database.

## Alternatives considered
- **asyncpg**, which the services use: no SQLAlchemy Core without an event loop, and the layer is synchronous.
- **The snippet's user as the only guard:** owners paste administrators' passwords.
- **`options=-c ...` at connection time:** PgBouncer refuses startup options it was not told to accept.
- **Intervals as `timedelta`:** psycopg makes a month 30 days.
