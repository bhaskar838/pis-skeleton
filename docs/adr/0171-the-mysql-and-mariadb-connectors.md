# ADR-0171: The MySQL and MariaDB connectors
- Status: Accepted (P5-T1c). Builds on ADR-0152 (the SDK's database layer), ADR-0153 (the Postgres connector and the
  database contract suite) and ADR-0166 (what a database's server is trusted by)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors, their drivers and safety rules), §8.8 (SSRF), §13 Phase 5;
  Phase 5 plan D1, D2, P5-Q8

## Context
MySQL and MariaDB hold most small businesses' web shops, billing and booking systems. They speak one protocol and keep
one catalog, and have grown apart in details that matter to a reader: how a statement is timed, what a certificate is
signed by, which types exist. Both let an application write things no other database takes: a date of zeros for "none",
the 31st of February, a time of 838 hours. Every one of those must neither stop a sync nor become something else.

## Decision

### 1. One class, two packages
`connectors/mysql` holds the connector. `connectors/mariadb` is its own package, with its own spec (a user's name may be
80 characters long there, 32 in MySQL) and nothing else. Where the two part, the server is asked which it is, never the
owner's choice: an owner who takes one for the other still connects, and reads the same.

The driver is PyMySQL: pure Python, so the image needs no client library. It is held to 1.2.4 or later, for §2.

### 2. Connecting
- **The address.** The socket is opened here, to the address the egress guard checked, and handed to the driver. TLS
  verifies the name the owner typed, by the owner's CA, else Mozilla's roots.
- **No TLS, no sign-in.** The driver refuses a server that offers no TLS before it sends anything, the user's name
  included. A test speaks the protocol's first words and hears nothing back.
- **A pinned certificate, whoever signed it.** A new MySQL makes a CA for itself and signs its certificate with that; an
  owner has nothing else to hand over. The certificate is compared as soon as TLS is made, before anything is written:
  Python's own check of a chain takes the pinned one as its end (`VERIFY_X509_PARTIAL_CHAIN`), and its fingerprint must
  be the one pinned, so pinning a CA does not trust what the CA signs.
- **MariaDB's own certificate** (11.4 and later) is made anew at every start, so a pin of it lasts until then. Its
  own clients prove it another way, with the password; PyMySQL does not. An owner gives the server a certificate that
  stays, or connects through a tunnel.
- **What a server can do to its reader.** It can ask for a file of the client's: refused. It can answer with something
  that is no protocol, at which the driver raises whatever it was doing: that ends the connection, as the server's
  error. It can say nothing: the connect timeout ends that, and the statement timeout, with thirty seconds to spare, a
  silence later.

### 3. Two guards against writing
1. **The user.** The snippet grants `SELECT` on one database, and nothing else.
2. **The session.** `READ ONLY` for the session and for the transaction, and rolled back whatever happens. MySQL ends a
   transaction before it creates or drops a table, which would lead out of a read-only one; it refuses the statement
   first (error 1792), for an administrator too, which a test asks of both engines.

Isolation is `READ COMMITTED`: at the default level a long read makes the server keep every old row until it ends.
The timeouts are the session's own (`max_execution_time` in milliseconds, or MariaDB's `max_statement_time` in seconds;
the locks' two), with `wait_timeout` for a session DCS lost. A server too old for one goes without it.

### 4. The catalog is read, not each table's text
SQLAlchemy asks every table for its `SHOW CREATE TABLE` and reads the text back. That needs a further privilege for a
view; stops at the first view whose tables or definer are gone, and restored databases are full of them; takes a unique
index over `(a, lower(b))` for one over `a`; and puts its own types between the driver and DCS (a time of 27 hours
becomes 03:00). So `Catalog` asks `information_schema` four questions for a whole database, by a user who may only
`SELECT`, and answers discovery as the inspector does (`discovery.Catalogue`). A column's type is the server's own
words.

A connection's database is the source (`namespace: "database"`): MySQL's schemas are databases. A second database is a
second source, with its own name, schedule and grant.

Left out: MariaDB's sequences, which it lists as tables, and `VECTOR` columns, a model's numbers. A table that keeps its
history (`WITH SYSTEM VERSIONING`) gives today's rows.

### 5. Values
| In the database | Read as |
|---|---|
| `0000-00-00`, alone or with a time | null, and counted (`value_is_none`): MySQL's way of writing "none" |
| `2026-00-00`, `2026-02-31` | the server's text: somebody meant something |
| `TIME` | the server's text: up to 838 hours, or negative |
| `TIMESTAMP` | an instant, with its offset (the session is in UTC) |
| `DATETIME` | what it says, with no offset: MySQL does not know one |
| `BIT` | a whole number |
| `TINYINT(1)` | a whole number: it is MySQL's boolean and may hold 7 |
| JSON, `ENUM`, `SET` | the server's text |

The session's `sql_mode` is `ALLOW_INVALID_DATES` alone, so that the mode an owner's server runs in changes nothing.

### 6. Keyset pages over a key ordered two ways
MySQL orders an `ENUM` by its place in the declaration and compares it as text. Pages of such a key end where the next
begins only by luck, and rows are lost without a word. A new hook, `DatabaseConnector.ordered`, says what a key's column
is ordered and compared by: here its text under a binary collation. A test reads eighty-one rows of an `ENUM`, `SET` and
zero-date key two at a time.

### 7. What this found in the layer below
All four concern every engine, Postgres included, and are fixed there:
- **A unique index is not always a key.** One that is partial (`WHERE active`), or over an expression, was taken for the
  key of a table with no primary key: rows alike in its columns would have been skipped. `discovery.identifies` now says
  which may serve, for what is shown and for what is read.
- **A table with no key was asked for whole.** A driver that must read an answer to its end would have read a billion
  rows to find the table too large. It is asked for one row more than the guard allows.
- **The tables a foreign key names were looked at too**, which fails where DCS may not see them.
- **A dialect may round a `DOUBLE`** into a decimal. It is read as the driver has it.

And in Postgres's connector, a sign-in nobody answered was `timed_out`, whose words speak of a slow query. It is
`unreachable`: a firewall.

### 8. Reasons
From the server's error numbers, and the driver's own. One is not what it says: 1045, access denied, after the sign-in
is a view that runs as an account the server no longer has. It is `forbidden`: `unauthorized` would tell the owner their
password had stopped working.

## Consequences
- S-04 offers MySQL and MariaDB wherever their entries are, and the plan (O-03) sends their owners to it: both ask what
  the release ships (ADR-0167).
- The snippet's `GRANT` names the database in backticks, where MySQL reads `_` as any letter: `shop_a` also grants
  `shopXa`, if there is one. Escaping it is wrong on a server with `partial_revokes`, so it is left.
- `connectors/mariadb` needs `connectors/mysql`: they ship together.
- The nine cases of the contract suite and the shared ones run on MySQL 8.4 and MariaDB 11.8, the current long-term
  releases, on CI and the build server (`DCS_TEST_MYSQL_IMAGE`, `DCS_TEST_MARIADB_IMAGE` for others).
- Changes from the binary log are not read: deletions come from the whole re-read (ADR-0152).

## Alternatives considered
- **mysqlclient**, faster: a C library to build for two processors and patch, and TLS settings that depend on which of
  the two companies' library it was built with.
- **asyncmy**, which §5.6 names beside PyMySQL: the layer is synchronous.
- **One package for both engines:** a source keeps its connector's name, and an owner of MariaDB looks for MariaDB.
- **A date of zeros as text:** no analysis reads `0000-00-00`, and every date column with one would stop being a date.
- **Refusing a table with a broken view beside it:** the view is none of its business.
- **Every database a user may see as one source, as with Postgres's schemas:** a shared server's user sees other
  businesses' names.

## Tests
- `connectors/mysql/tests/test_mysql.py`: the driver against stand-in servers (certificates, no TLS, a request for a
  file, broken protocol, silence), sessions, the catalog's rows, values, reasons.
- `mysql_servers.Cases`, run by `test_mysql_db.py` and `test_mariadb_db.py` on real servers, with the contract suite and
  what each engine alone has.
- `dcs_connector_sdk/tests/test_sql_*.py` and `connectors/postgres/tests/test_postgres_db.py`: §7.
- `apps/web/lib/databases.test.ts`: the snippet, quoted as MySQL does.
