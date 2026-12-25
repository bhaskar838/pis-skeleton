# ADR-0173: Warehouses, and the BigQuery connector
- Status: Accepted (P5-T1f). Builds on ADR-0152 (the SDK's database layer), ADR-0153 (the database contract suite),
  ADR-0122 (the OAuth broker) and ADR-0125 (sync schedules)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors, their drivers and safety rules), §5.10 (OAuth), §8.8 (SSRF),
  §13 Phase 5; Phase 5 plan D1, D3

## Context
A business that has outgrown spreadsheets often gathers its data in a cloud warehouse, and Google Analytics gives its
raw events to BigQuery and to nothing else. To DCS a warehouse is a database: datasets of tables, chosen by the owner,
read whole and then by what changed. Three things are different.

- **It costs.** Its owner pays for what each query scans. Asked every six hours as a Postgres is, a table of 100 GiB
  that is not partitioned would have some 12 TiB scanned in a month.
- **It has no connection.** Everything goes over the vendor's HTTPS address, with a sign-in of the vendor's.
- **It keeps no promise about keys.** A primary key in BigQuery is a note for its optimiser; rows may repeat it.

## Decision

### 1. `Warehouse`: a table connector over HTTPS
`sql.warehouse.Warehouse` is a `TableConnector` (ADR-0172 §1) that is given a `requests` session, as an API's connector
is. So the egress guard, the rate limit, the retries and the simulator's address are those of the APIs, and there is no
driver: Google's client libraries bring gRPC, Arrow and a way to find credentials on the machine they run on, none of
which belongs in the acquire worker. The two adapters the spec names (`sqlalchemy-bigquery`, `snowflake-sqlalchemy`)
are not used for the same reason.

What is asked is still built by `sql.statements` alone. `render` writes one of its `SELECT`s in the warehouse's
dialect: every name in quotes, every value beside the text as a typed parameter.

The acquire worker asks `over_https(shipped)` for the class that wants a session, and `SyncActivities.connector` gives
every kind of source its connector. A warehouse is a source of the channel `database` in every other way: its tables,
its sealed discovery, its state.

### 2. Rows as they lie, changes by a query
| What is read | How | What it costs the owner |
|---|---|---|
| A table, whole | `tabledata.list`, page by page from its first row | nothing |
| What changed since the last sync | one query, its answer page by page | what it scans |
| A view, an external table, or a table of more rows than one sync reads (`wheels.db_max_rows`) | queries in the key's order, which the next sync goes on with | what they scan |
| Tables that come one a day (`events_20261225`) | `tabledata.list`, day by day | nothing |

A query's pages come from one answer: a page asked for alone would scan the table again.

**The limit.** Every query says the most it may be charged for (`maximumBytesBilled`): BigQuery refuses it before it
runs, and for nothing. The limit is what is left of the panel's `wheels.warehouse_max_scan_gib` (10 GiB a sync, all its
tables together). When changes cost more than that the table is read whole instead, as it lies (`changes_cost_too_much`
in the log); where that cannot be, the stream ends with a new reason, `cost_limit`. A query that ran too long may be
charged for, by an amount nobody says: that sync asks no other.

**Once a day.** A warehouse syncs every `wheels.warehouse_sync_minutes`, a day, unless its owner chose otherwise.
`connector_spec.WAREHOUSES` names the engines; a test holds the shipped connectors to it.

**Nothing twice.** `OpenTable.mark` is what a table says of its last change (`lastModifiedTime`). A table with the mark
it had after the last sync is left alone: no query, no page. A table still being streamed into has none, for its
rows move no time stamp until they are stored.

### 3. Keys nobody holds the rows to
`OpenTable.enforced` says whether the engine keeps its key unique. Where it does not, the key is looked at before a
table is read whole. A key its *owner* named that repeats is refused, as in every engine (`key_not_unique`). One the
table *declares* that repeats is set aside (`declared_key_repeats` in the log) and the table is read as one without a
key: the owner never named it, and should not be told to correct it.

### 4. Tables that come one a day
Google Analytics' export and every loader that shards by date make a table a day. They are one stream, `events_`. A row
is known by its day and its place in that day's table (`_day`, `_day_row`), for the export has nothing better. Google
rewrites a day for three days after it, so each sync reads the last three days again (`Cursor.settles`); older days are
never read twice.

### 5. Signing in
Two ways, and the first is what an owner is offered first:

- **Their Google account** (`oauth2`, provider `google`, the scope `bigquery.readonly`). The broker, the token's
  refresher and the "sign in again" notice were an API's and are now any source's DCS reads (`READ_CHANNELS`). A
  database has no streams when its owner signs in, so it asks for all of its connector's scopes.
- **A service account's key**, made with the commands S-04 shows (`bigquery.dataViewer` and `bigquery.jobUser`). It
  signs a short assertion here (`signed`, RS256 with joserfc) and is sent nowhere. The file names a token address of its
  own, which is not asked: the key would sign for whoever wrote the file.

`bigquery.readonly` cannot change data. A service account with those two roles cannot either. The contract suite's
"asks nothing but reading" is held by the stand-in, which notes every request.

### 6. What does not apply
A warehouse shows its vendor's certificate, signed by the public CAs, and nobody pins it: `tls` other than `public` is
refused (422), and asking for its server's certificate is 409 `vendors-certificate`.

### 7. A bug found on the way, in every engine
An increment stopped by the row guard inside its lookback window kept a position the next sync did not use: it began at
the cursor again, was stopped at the same place, and never got past it. It now goes on from where it stopped. The case
needs more rows inside the lookback than one sync reads.

## Consequences
- S-01, S-08 and the schedules treat a warehouse as a database. S-04's words for one, and its sign-in with Google, are
  P5-T8c's: until then only the API makes such a source.
- Google may want to verify DCS's app before many people sign in with `bigquery.readonly`, as it does for the scopes of
  Ads and Analytics (P4-Q2). A service account's key needs no such thing.
- **Not seen against Google itself.** The stand-in answers as Google documents. A real project is needed to see that it
  does, above all for a table that wants its partition's column named in every query (P5-Q14).
- What DCS's queries cost shows in the owner's own bill under the label `app: dcs`.
- What is deleted from a table stays in core, as with every source (P5-Q12).

## Alternatives considered
- **The Storage Read API**, Google's fastest: gRPC, a second host, and it is charged for. `tabledata.list` is free and
  fast enough for the panel's ten million rows a sync.
- **Queries for everything**, as the SQLAlchemy adapters do: a whole read of 100 GiB each week is billed each week.
- **Asking what a query would cost first** (`dryRun`): a second request that says what `maximumBytesBilled` enforces.
- **BigQuery's change history** (`APPENDS`, `CHANGES`): it needs a setting on every table and scans what it reads all
  the same.

## Tests
- `connectors/bigquery/tests/test_bigquery.py`: the connector against `bigquery_api.py`, a stand-in that runs the SQL it
  is sent on SQLite and is as strict as Google where it matters: the billed limit, a partition filter, pages, a query
  that is not finished yet, slow-down answers, an assertion's signature and life. The database contract suite runs on
  it.
- `packages/py/dcs_connector_sdk/tests/test_sql_warehouse.py`; `test_sql_connector.py`: the interrupted increment.
- `services/acquire_worker/tests/test_warehouse.py`: a source made, signed in with Google, checked, looked at, its token
  refreshed, probed and refused, by the worker's own logins.
- `tests/connector_templates/test_bigquery.py`: a shop's tables through every worker into core, and the next sync.
