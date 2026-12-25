# ADR-0152: Connector Spec v2 and the database layer
- Status: Accepted (P5-T1a1: §1, the contract; P5-T1a2: §2 to §7, the SDK's database layer). Builds on ADR-0116 (the
  Connector SDK and Connector Spec v1), ADR-0117 (the acquire worker, sync state, the egress guard), ADR-0118 (the
  secrets write path), ADR-0119 (a dataset named after its table), ADR-0022 (flattening structured data)
- Date: 2026-12-24
- Spec references: §5.4 (the connector interface), §5.6 (direct database connectors: drivers, discovery, keyset
  snapshots, cursor increments, the safety rules), §8.8 (SSRF), §17 (versioned contracts); Phase 5 plan D1, D2, D4,
  P5-Q8

## Context
Phase 5 adds the database channel (§5.6): Postgres, MySQL and MariaDB, SQL Server, Oracle, MongoDB, BigQuery and
Snowflake, then the Bridge's `sql` adapter for the same engines on a client's premises. A database is not an API:
its streams are tables nobody knows until discovery looks, it is reached by a host name the owner types, some
engines sign in with a key pair, and every connection must be unable to change anything. Connector Spec v1 cannot
say any of this, and its schema is strict (`additionalProperties: false`), so even an optional field is a new version
(contracts README).

## Decision

### 1. Connector Spec v2 (`contracts/connector_spec.v2.json`)
v2 is v1 plus what a database needs; every v1 document is a valid v2 document once its version says `2.0`.
- `database` (new, optional): `engine` (postgres, mysql, mariadb, mssql, oracle, mongodb, sqlite, bigquery,
  snowflake), `namespace` (what holds the tables: `schema`, `database` or `dataset`), `default_namespaces` (whose
  tables keep their bare names as streams, §4), `transport` (`tls`: the engine's own protocol, TLS verified;
  `https`: a REST API; `file`: no network, read on the machine by the Bridge), `networks` (`direct`, `ssh`,
  `bridge`) and `snippet` (what the owner runs to make DCS's read-only user, with placeholders `{{user}}`,
  `{{password}}`, `{{database}}`, `{{namespace}}`, `{{public_key}}`; filled in the browser, never stored).
- `auth` gains `generated_key_pair` (`rsa_2048` or `ed25519`): DCS makes the key pair, the acquire worker keeps the
  private half (P4-Q7), and the owner registers the public half (Snowflake's `RSA_PUBLIC_KEY`). It lists no fields.
- A setting may have format `hostname`, and `hosts` may name it: the egress guard checks a database's host as it
  checks a shop's address.
- `streams` may be empty.

Rules a schema cannot say (`dcs_contracts.connector_spec.spec_errors`): a database lists no streams (they are the
tables discovery finds) and takes no webhooks; `transport: file` is reached only through the Bridge; `https` and
`file` take no SSH tunnel; a `tls` database reached directly names its host setting in `hosts`. An API connector
still needs at least one stream chosen by default. The 28 API connectors stay on v1; the reader checks a document
against the version it names (Mapping Spec's way, ADR-0065), and `is_database`, `generated_auth` and `version_of`
help its readers. `key_auth` returns key auths only, so nothing reads fields a generated key pair does not have.

### 2. One layer for every SQL engine
`dcs_connector_sdk.sql` holds the database connector's base: SQLAlchemy Core (MIT) for reflection, identifier quoting
and dialects, over §5.6's drivers, which each engine's package brings (psycopg 3, PyMySQL, pyodbc with msodbcsql18,
python-oracledb in thin mode). Sync API, in the extract activity's reading thread, as REST connectors run. The
acquire worker gives the connector a way to connect (the address the egress guard checked, TLS, a tunnel: P5-T2a
and P5-T2b);
the connector never opens a socket of its own choosing.

### 3. Nothing a DCS session does can change the database
- **Only `SELECT`, written by DCS.** Every statement is built with SQLAlchemy Core from identifiers reflection found;
  nothing the owner types becomes SQL (a table is chosen by its stream name, which discovery maps back to the
  reflected identifiers). A property test compiles the builder's statements over generated tables and finds nothing
  but one `SELECT` each.
- **A session that cannot write**, as far as each engine allows: a read-only transaction (Postgres, MySQL and
  MariaDB, Oracle, SQLite's `query_only`), always rolled back, never committed (SQL Server, which has no read-only
  transaction, rolls back too). A statement timeout and a lock timeout (panel settings) start every session. Each page
  of a table has a transaction of its own (ADR-0192).
- **The read-only user** the snippet makes is the first line of defence; the session is the second, for an owner who
  gives DCS a user that can write. Guard tests prove both per engine: DDL and writes fail from a DCS session.

### 4. Tables are streams with stable names
A table's stream name is its name when it sits in a default namespace and is already a valid stream name
(`orders`); otherwise its namespace and name made safe and an 8-character hash of the exact identifiers
(`sales.order_lines` is `sales_order_lines_d10856ad`, `sales_order.lines` is `sales_order_lines_34492263`), so
`Orders` and `orders` never meet and the name never changes while the table keeps its name. Names are at most 64
characters, as `sync_state` and the manifest allow. Two tables that would still share a name (a table literally named
like another's hashed name) are both left out of discovery and counted (`left_out`), and neither can be read. The
name is the dataset's (ADR-0119), so core IDs stay stable across syncs.

### 5. Discovery
Schemas, tables and views (system schemas left out), columns with their declared types and nullability, primary
keys, unique indexes, foreign keys, the engine's row estimate (never a `COUNT(*)`), and cursor candidates:
date-time columns named like a last change (`updated_at`, `modified`, `last_modified`, `changed_at`, ...), MySQL's
`ON UPDATE CURRENT_TIMESTAMP` and SQL Server's `rowversion`, not-null and indexed ones first. The owner confirms a
cursor; the heuristic only proposes. One answer holds at most 5,000 tables; the rest are counted.

### 6. Reading
- **Snapshot:** keyset pages ordered by the primary key (or a not-null unique index): `WHERE (k1, k2) > (v1, v2)`
  written out as `k1 > v1 OR (k1 = v1 AND k2 > v2)`, which every engine reads alike, `LIMIT` the page size. The
  position after each page is kept in the stream's state, so a table larger than the per-sync row guard is read over
  several syncs from where the last stopped (state `mode: snapshot`, `position`). When a snapshot starts, the
  cursor's highest value is noted (`high_water`); once it ends, increments read from there.
- **Increment:** pages ordered by (cursor, key), from the stream's cursor inclusive, P4's hashed boundary keys
  dropping rows read before (`CursorTracker`). A date-time cursor starts a few minutes earlier (panel lookback) for
  transactions that commit after a later one; the loader updates those rows in place. An engine may bound a read
  above (SQL Server's `MIN_ACTIVE_ROWVERSION()`). An increment past the row guard stops there too and goes on from
  its position at the next sync (`mode: increment`).
- **Re-read:** every 7 days (panel) a stream is read whole again, as a snapshot (`whole_at` says when one last
  began). It reads rows whose cursor never moved (null, or missed beyond the lookback), and a whole read is what
  deletions are found against (P4-Q5: recorded in Bronze, applied to core in P7).
- **No key:** a table or view with no primary key and no not-null unique index is read whole each sync in one
  streamed statement while it holds no more rows than the row guard; past it the stream fails `table_too_large` and
  the owner names key columns. The database does not vouch for them, so each whole read first asks whether they are
  empty or repeated in any row (one grouped statement) and fails `key_not_unique` rather than skip rows.
- **The state names its columns:** its key and cursor columns, so values of columns the owner has since replaced are
  never read as another's: the table is read whole again (ADR-0154).
- **Sampling** (`TABLESAMPLE` where the engine has it, else the first rows by key) is for previews and profiles,
  never for loads.

### 7. Values
A row becomes a record of text, whole numbers, booleans and nulls only, the same in landing and Bronze, so Bronze can
be rebuilt from landing byte for byte: decimals and floats as their exact text (`NaN`, `Infinity` spelled out),
date-times in ISO 8601 (with the offset when the column has one, without when it has none), dates, times and
intervals in ISO 8601, UUIDs and network addresses as text, binary as `\x`-prefixed hex, and JSON and arrays as
compact JSON text in one column, its numbers as the driver read them: a database's value is one cell, never
flattened into child tables (MongoDB's documents are, ADR-0022). A value larger than the panel's cap is left null
and counted (`value_too_large`); a driver's type no engine package adapts is kept as its text and counted
(`value_as_text`). Landing holds each page as JSON lines (`application/x-ndjson`).

## Consequences
- S-04 draws its form and snippet from a database connector's spec, as S-03 does for APIs.
- `sync_state` keeps a snapshot's position beside the cursor (state version 2; version 1 states still read).
- The acquire worker grows a database branch beside the REST one (P5-T2a); landing, Bronze, checkpoints and the
  manifest are shared.
- DB2 and IBM i, mainframes and CDC stay out (P9+, §5.6).

## Alternatives considered
- **dlt's `sql_database` source:** it keeps its own incremental state (P4's D2 spike) and reads through its own
  pipeline.
- **A separate database contract:** two documents for one interface; v2 keeps one spec and one reader.
- **Raw DB-API without SQLAlchemy:** every engine's quoting, reflection and paging written by hand.
