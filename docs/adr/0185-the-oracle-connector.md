# ADR-0185: The Oracle connector
- Status: Accepted (P5-T1d, its first half). Builds on ADR-0152 (the SDK's database layer), ADR-0153 (the database
  contract suite), ADR-0166 (what a database's server is trusted by), ADR-0171 (a catalog read by DCS itself) and
  ADR-0175 (SSH tunnels)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors, their drivers and safety rules), §8.8 (SSRF), §13 Phase 5; Phase 5
  plan D1, D2, D13

## Context
Oracle is what larger distributors, hospitals and manufacturers run their ERP on, much of it older than ten years. Three
things set it apart from the engines before it. Its driver opens its own connections, and goes where the server sends
it. Its read-only transaction lets a `CREATE TABLE` through. And its dates hold more than Python's do.

## Decision

### 1. The driver
python-oracledb in its thin mode (Apache-2.0 or UPL-1.0): the protocol in Python and Cython, for both processors, with
none of Oracle's own client in the image. It reads 12.1 and every release since. Its major version is held
(`>=26.2,<27`), for §2.

A source is one schema (`namespace: "database"`), as with MySQL: the user that owns the tables is what an owner names.
A plain name is kept in capitals, as Oracle keeps it; one typed in double quotes is taken exactly.

### 2. Where the driver connects to (`wire.py`)
The driver takes an address and opens a socket of its own: nothing can be handed to it. A listener may answer
`REDIRECT`, as a cluster's does, and the driver connects to whatever address it is given, with no option not to. That is
a request to any address inside DCS's network, made by whoever runs the server (§8.8). And until the user is signed in,
it waits for a silent server without end.

So the module `socket`, as the driver's network code sees it, is ours:
- It opens one connection for each session, to the address the egress guard checked, whatever the driver asks for. A
  second is `redirected`: the owner of a cluster names one server of it.
- A wait "without limit" ends after the connect timeout. Once signed in, `call_timeout` limits every answer.
- Outside a session of DCS's it opens nothing at all.

TLS (TCPS) is made by the context every engine shares (`tls_context`), for the name the owner typed: the owner's CA,
else Mozilla's roots, or a pinned certificate, whoever signed it (`PINS_ANY`). The driver turns a context's own check of
the name off and compares names its own way; it is given an object that answers to that and does not obey. Inside an SSH
tunnel the listener's plain port is spoken to.

The unit tests put a listener that redirects in front of the driver, and one that says nothing: if a new release of the
driver finds another way out, they fail.

### 3. Guards against writing
1. **The user.** The snippet grants `READ` on each table and view, not `SELECT`: a `SELECT … FOR UPDATE` could hold an
   owner's rows.
2. **The transaction** is `READ ONLY`, and rolled back whatever happens. It refuses changes to rows (ORA-01456). It
   does not refuse `CREATE`, `DROP` or `TRUNCATE`: Oracle ends it first, and runs them.
3. **The session sends `SELECT`, and nothing else** (`DatabaseConnector.SELECTS_ONLY`, new). What a statement is shows
   from how it was built: a compiled `Select`, or a text of ours beginning with `SELECT`; the engine's own words for a
   session are said in `own_statements`. All else ends the session before it is sent.
4. **From Oracle 23ai the server is told to refuse writing** (`ALTER SESSION SET READ_ONLY = TRUE`). A server that does
   not know the word is read without.

What is left, on a server before 23ai: an owner's own view may call an owner's own function that writes in a
transaction of its own. DCS cannot see that from outside, and it does so for whoever reads the view.

### 4. The dictionary
Five queries of the `ALL_` views for a whole schema, by a user who may only read. What was MySQL's (ADR-0171 §4) is now
the SDK's, for every engine that needs it: `sql/dictionary.py`. `Dictionary` answers discovery and reading from what an
engine's package says of a namespace (`tables`, `fields`, `primary`, `indexes`, `links`); `Asked` is one whose queries
name their parts alike, asked once and put together in one place. MySQL's catalog lost 150 lines to it.

Left out: temporary tables, the storage of nested tables and indexes, logs of materialised views, dropped tables in the
recycle bin, invisible columns. A materialised view is shown as the view it is. Of a table that is read, these columns
are left out: `BFILE`, `VECTOR`, `XMLTYPE`, and any of the owner's own object types.

A key that is not held to (`DISABLE`, `NOVALIDATE`) identifies nothing.

### 5. Values
| In the database | Read as |
|---|---|
| `NUMBER(10)`, `INTEGER` | a whole number |
| `NUMBER`, `NUMBER(14,2)`, `FLOAT` | a decimal, never through a float |
| `BINARY_FLOAT` | the shortest number that is the same four bytes: 0.1 |
| `DATE` | its date with its time: Oracle's `DATE` always has one |
| `TIMESTAMP` | what it says, to the nanosecond where it holds one, and before the year 1 |
| `… WITH TIME ZONE` | an instant, with the offset it was written in |
| `… WITH LOCAL TIME ZONE` | an instant, in UTC |
| `INTERVAL` | ISO 8601: `P3DT4H5M6.5S` |
| `CHAR` | with its padding |
| an empty text | null: in Oracle they are one |
| `RAW`, `BLOB` | hex |
| `CLOB`, `LONG`, `JSON` | text |

Dates are asked for as text (`TO_CHAR`) and given back the same way. The driver would make them Python date-times on
DCS's side, which have no year 44 BC, no nanoseconds, and lose the zone. `dictionary.Declared` may now say how a column
is asked for, bound and read, which is SQLAlchemy's own mechanism for a type.

### 6. A transaction for each page
A read-only transaction sees the schema as it was when it began, for which the server keeps the old rows a while and no
longer (ORA-01555, "snapshot too old"). A first read of a large table would end in it. Each page begins another
(`between_pages`, new, which does nothing for the other engines; every engine does since ADR-0192): keyset pages need no
common moment, and a row changed meanwhile is read as it is by then.

### 7. Reasons
From Oracle's numbers and the driver's. Three needed a second look: a failed connection is DPY-6005 whatever it met, and
says why in the error behind it; a listener's own refusal is a number inside the words; and a statement past its time
that does not end when asked is "connection closed", with a timeout behind it.

`redirected` is a new code (`CheckReason`), which S-04 and S-08 put in words.

### 8. The snippet
Oracle has no `GRANT … ON SCHEMA` before 23ai, so the snippet is a block that grants each table and view, and says which
it could not. A password is written in double quotes, which none may hold, and Oracle takes 30 characters at most before
23ai: *Make a strong password* now makes 30 letters and digits for every engine, always with a capital, a small letter
and a digit.

### 9. What this found in the layer below
A kept position is bound as Python holds it, which forgets the last three digits of a nanosecond: rows sharing a
microsecond were read twice. It is bound as its text where Python would change it.

## Consequences
- S-04 offers Oracle wherever its entry is, and the plan (O-03) sends its owners there: both ask what the release ships
  (ADR-0167).
- Two sessions of one process share the replaced module; each has its own way (`ContextVar`). DCS uses python-oracledb
  nowhere else, and something that did would be refused a connection.
- Tests run on Oracle Database Free 23.26, from Oracle's own registry, for both processors: 2.5 GB on disk, and three
  of memory at most while they run. Its terms were accepted for DCS on 2026-12-25; it is never shipped.
- **Not tried:** releases before 23ai (the guard for them is, with the word taken away), clusters, and a listener that
  speaks TCPS itself: the tests put TLS in front of one that does not.
- Changes from the redo log are not read: LogMiner is, in Oracle's words, no tool for that.

## Alternatives considered
- **The thick mode, with Oracle Instant Client:** a large library under a licence of its own, and connections made in
  C, where nothing of §2 can be done.
- **Following a redirect to an address the guard checks too:** the egress guard could check it. A cluster's own
  addresses are private in almost every office, and refused; the message would then be of an address the owner never
  typed. When a client with a public cluster asks, `Sockets` is where it goes.
- **`GRANT SELECT ANY TABLE`:** one line instead of a block, and every schema of the server.
- **SQLAlchemy's own reading of the dictionary:** a query for each table, types that say less than the server does, and
  comments, sequences and identity columns DCS has no use for.
- **Dates as the driver reads them:** §5.

## Tests
- `connectors/oracle/tests/test_oracle.py`: the driver against stand-in listeners (certificates, no TLS, a redirect, a
  refusal, no protocol, silence), sessions, the dictionary's rows, values both ways, reasons.
- `test_oracle_db.py`, on a real server: the contract suite, a schema of awkward tables, every guard of §3 as the
  schema's owner, the timeout, a change between two pages, trust.
- `dcs_connector_sdk/tests/test_sql_dictionary.py`, `test_sql_connector.py`: §3, §4, §6, §9.
- `apps/web/lib/databases.test.ts`: the snippet, the password, the reason's words.
