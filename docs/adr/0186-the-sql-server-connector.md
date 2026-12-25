# ADR-0186: The SQL Server connector
- Status: Accepted (P5-T1d, its second half). Builds on ADR-0152 (the SDK's database layer), ADR-0153 (the database
  contract suite), ADR-0166 (what a database's server is trusted by), ADR-0175 (SSH tunnels) and ADR-0185 (sessions
  that send `SELECT` alone, the shared reading of a catalog)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors, their drivers and safety rules), §8.8 (SSRF), §13 Phase 5; Phase 5
  plan D1, D2, D13

## Context
SQL Server is under most of the business software sold for Windows, on a server in the office or as Azure SQL Database.
§5.6 names its driver: pyodbc over Microsoft's ODBC Driver 18. That driver is a closed library in C which connects by
itself. It follows a server that sends it to another address, and goes to a mirror whose address the server told it. It
cannot be given one connection's own CA, a socket, or a checked address together with the name on the certificate. SQL
Server also has no read-only transaction, and orders text by rules that depend on how the text was sent.

## Decision

### 1. The driver
pyodbc (MIT-0) over Microsoft's ODBC Driver 18, for both processors, from Microsoft's signed repository and held to its
key, which is kept in this repository (`infra/docker/microsoft.asc`). It is in one image only: the Dockerfile's target
`acquire`, the acquire worker's. The other services keep the image they had.

Its licence was accepted for DCS on 2026-12-25. That text speaks of developing and testing applications, and of passing
the driver on inside them; of running it in a service it says nothing, for or against. DCS passes it on to nobody: the
image stays on DCS's own servers, with the licence in it. A lawyer reads it before the first client (P5-Q16).

A source is one database, and its schemas are namespaces; `dbo` is the usual one.

### 2. Between the driver and the server (`gate.py`)
The driver is told that the server is on this machine, without TLS. What it finds there is a `Gate`: a listener on
127.0.0.1 which takes one connection and no second, and goes to the server itself.

- **Where:** to the address the egress guard checked, or the SSH tunnel, and nowhere else. A server that answers a
  sign-in with another address (`ROUTING`, as an availability group's listener and Azure's gateway do) is
  `redirected`; a mirror's address is taken out of the answer before the driver sees it.
- **TLS** is made by the context every engine shares (`tls_context`), before a byte of the sign-in passes: the name the
  owner typed against their CA or Mozilla's roots, or a pinned certificate, whoever signed it (`PINS_ANY`). SQL Server
  begins TLS inside its own protocol, which is why no ordinary proxy could do this. A server without TLS is told
  nothing. Inside an SSH tunnel an old server's TLS, or none, is enough.
- **Silence:** the driver ends a statement itself about two seconds after the panel's limit, and says so to the server.
  What it asks while it connects has no limit: there the gate gives up, 30 seconds after that same limit.

Of the protocol, whose description Microsoft publishes, the gate reads the greeting and the answer to the sign-in. After
that it passes on what it is given: the server's bytes as they come, and the driver's packets each by itself. SQL Server
takes one record of TLS for one packet and ends the connection on two in a record, which is what a statement longer than
a packet became at first (*What the first real server showed*). The sign-in's password goes through the gate in memory
and nowhere else.

As the driver names the gate's address and not the server's, a sign-in to Azure SQL Database says which server it is
for in the user's name (`dcs_reader@shop`), as Azure asks. The connector adds that.

### 3. Guards against writing
1. **The user.** The snippet makes a login that is only in `db_datareader`: every table of that one database, now and
   later, and nothing else.
2. **The session sends `SELECT`, and nothing else** (`SELECTS_ONLY`, ADR-0185 §3), and is rolled back whatever happens.
   In SQL Server, unlike Oracle, a rollback undoes a `CREATE TABLE` and a `TRUNCATE` too.
3. **The owner's programs come first.** `LOCK_TIMEOUT` ends a wait for their locks, `DEADLOCK_PRIORITY LOW` has DCS be
   the one that gives way, and `READ COMMITTED` holds no lock once a row is read.

No connection is kept for later (`pyodbc.pooling = False`). pyodbc asks for a pool unless told not to: the owner's
server would stay connected after DCS is done with it.

`WITH (NOLOCK)`, which many reports use to stay out of the way, is not used: it returns rows that were never committed,
some twice and some not at all.

### 4. Changes by `rowversion`
A `rowversion` column (once called `timestamp`) is moved by the server on every change, whatever program made it: it is
offered first as a cursor. It has one trap. A transaction takes its number when it changes the row, not when it ends:
one still under way holds a number that others have already passed. DCS reads only below `MIN_ACTIVE_ROWVERSION()`, the
first number any open transaction holds.

That number is asked before the rows, in a statement of its own, and sent back as a value (`upper_bound(conn, cursor)`,
a new hook of the SDK; the new high water is taken under it too). Within one statement it would not be safe: a database
that lets readers pass writers, as Azure's do unless told otherwise, reads the rows as they were when the statement
began, while the function answers for the moment it is called. A change committed between the two would be passed by for
good.

A temporal table's start of row is offered the same way. It is the moment the transaction began, which the lookback
every date cursor has allows for.

### 5. The catalog
Four queries of `sys.*` a schema (`Asked`, ADR-0185 §4), by a user who sees what it may read. A column goes by the name
of its own type, and one of a type its owner made of another (`phone` of `nvarchar(20)`) by the other's. A user who may
only read is not shown the owner's types at all, so the column's own row has to tell. What only newer servers say of a
column is asked for only where the server has it, which its own catalog tells: its version would not, as Azure's says 12.

Left out of a table: a column only its owner's programs can decrypt (Always Encrypted), what a graph table keeps for
itself, a `vector`, and a type of the owner's own .NET code. The rest of the table is read.

An index that is filtered or disabled identifies nothing.

### 6. Values
| In the database | Read as |
|---|---|
| `decimal`, `money` | a decimal, never through a float |
| `real` | the shortest number that is the same four bytes: 0.1 |
| `datetime`, `datetime2` | what it says, to the seventh digit where it holds one |
| `datetimeoffset` | an instant, with the offset it was written in |
| `time` | text |
| `char`, `varchar` | text, whatever its code page, with its padding |
| `binary`, `varbinary`, `image`, `rowversion` | hex |
| `xml`, `json`, `uniqueidentifier`, `hierarchyid` | text, as the server writes it |
| `geography`, `geometry` | well-known text |
| `sql_variant` | text, as the server writes the type it holds: a `float` with sixteen digits; never a key |

Dates with a time are asked for as text (`CONVERT(…, 126)`): the driver gives a date-time to the microsecond, and the
server keeps ten times finer. Values are cut by the server at twice the panel's cap (`TEXTSIZE`), so a film in a column
never crosses the network, and what was cut is left out and counted.

**A key goes back as it came.** The driver sends every text as `nvarchar`. A `varchar` column of the older collations,
which are the default, orders `co-op` and `coop` otherwise than an `nvarchar` does; a page that began after a key
compared the other way would leave rows out. So each value is converted to its column's own type and collation in the
statement itself.

### 7. Reasons
From the server's error numbers, the driver's states, and the gate, which knows why a connection ended where the driver
only sees that it did. A missing database and one the user is not in are the same error to the server; the page's words
for `not_found` say both.

### 8. Two changes in the SDK
- `held_to(fingerprint, made_as)`: TLS made in memory, as the gate's is, can be held to a pin as a socket's is.
- `Spaces`: the catalogs of a database's schemas, each asked once a session.

## Consequences
- S-04 offers SQL Server wherever its entry is, and the plan (O-03) sends its owners there (ADR-0167).
- Code in C written by Microsoft runs inside the acquire worker, as libpq already does. It speaks to the gate alone.
- One listener on 127.0.0.1 is open while a session begins, for the one connection it takes; another program of the same
  container could take it first, and would find a server it has no password for.
- SQL Server's own certificate, made at each start when it is given none, cannot be pinned for long: S-04 shows another
  after a restart. An owner gives the server a certificate, or DCS goes through an SSH tunnel.
- On Azure, a client inside Azure is redirected unless the server's connection policy is *Proxy*. DCS is outside it.
- Not supported: Windows accounts and Microsoft Entra sign-ins; reading from a replica that is only for reading; servers
  before 2012.
- **Microsoft has no SQL Server for ARM.** The tests against a real one run on CI's x86 machine alone, on SQL Server
  2025; on the build server the driver is real and the server is the tests' own. Azure SQL Database itself is not tried,
  nor any release before 2025.

## Alternatives considered
- **python-tds**, the protocol in Python: it would take our socket, and there would be no gate. One person maintains it,
  and §5.6 names Microsoft's driver.
- **pymssql over FreeTDS:** the same limits as Microsoft's driver, and fewer of the newer types.
- **The driver's own TLS and `HostNameInCertificate`:** trust would come from files the whole machine shares, a pin
  would not be possible for a certificate a CA signed, and it would still follow a server anywhere.
- **Refusing redirects by the egress proxy or a network rule alone:** both stay as a second wall. Neither could tell the
  owner why.
- **Snapshot isolation for one moment of the whole table:** the owner would have to turn it on, and it costs the server.
  Keyset pages need no common moment.

## What the first real server showed
The tests ran on SQL Server 2025 for the first time in CI, after the connector was in the main branch. Six things were
not as the stand-in had them:

1. A statement longer than a packet (4,096 bytes) broke the connection: §2. The stand-in now hangs up as well.
2. A column of an owner's own type was missing for a read-only user: §5.
3. A connection that was over came back from the pool with the settings it had: §3.
4. A `datetime` inside a `sql_variant` was made a `datetime2` first, which added digits its owner never wrote.
5. The style that writes every digit of a `float` is known to servers since 2016 only; DCS reads older ones.
6. A page that ended at a `datetime` of a key could not be gone on from: DCS keeps such a value with six digits of a
   second, and that type takes three at the most. A value between two syncs was right already, and so was the agent's.

## Tests
- `connectors/mssql/tests/test_gate.py`: Microsoft's own driver through the gate, against a stand-in server that speaks
  the protocol: certificates, no TLS, a redirect, a mirror, silence at each point, a cut answer, a second connection.
- `test_mssql.py`: the spec, sign-in, the session's settings, the catalog's rows, types both ways, reasons.
- `test_mssql_db.py`, on a real server in CI: the contract suite by a date and by a `rowversion`, a schema of awkward
  tables, keys of every kind a row a page, a change under way in a database that lets readers pass writers, locks, the
  timeout, every guard of §3 as the database's owner, trust.
- `dcs_connector_sdk/tests/test_sql_connector.py`, `test_sql_dictionary.py`, `test_sql_tls.py`: §4 and §8.
- `apps/web/lib/databases.test.ts`: the snippet, with names and passwords that try to leave their quotes.
