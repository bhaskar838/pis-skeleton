# ADR-0116: The Connector SDK and Connector Spec v1
- Status: Accepted (P4-T4a1; §7 P4-T4a2). Builds on ADR-0003 (open-source components), ADR-0017 (the Ingestion Manifest),
  ADR-0022 (flattening structured data), ADR-0044 (no LLM on the data path). P4-T4b adds the acquire worker that
  runs connectors; P4-T7a the first real one (Razorpay). Amended by ADR-0119 §4: a table's dataset is named after
  it (`payments`, `invoices-line_items`), not numbered; by ADR-0124 §1-§2: a stream may read a search API (`POST`,
  a JSON body, a page cap) and a cassette may name the body it answers; by ADR-0126 §3: the session's retries are
  DCS's `Retrier`, a token per attempt; by ADR-0127 §4-§5: a connector with `webhooks` reads its events
  (`webhook_records`) and their time (`webhook_time`); by ADR-0130 §3-§4: where requests go is `base_for` (an
  account's own address, `BASE_FROM`), a stream may build its query and headers from its start, a paginator may be
  a class, and an answer without content ends the stream; by ADR-0131 §1: `stream_for` (a lookup before a
  stream), `transform` (each record as DCS keeps it) and `call` (a request beside a stream's pages); by ADR-0133
  §2: a Microsoft JSON date is a cursor, `absent_is_empty`, `check_request`
- Date: 2026-12-18
- Spec references: §5.4 (the connector interface: `spec`, `check`, `discover`, `read`; incremental cursors; rate
  limits), §5.5 (only the acquire worker decrypts credentials), §14.2 (CI never calls a vendor), §17 (versioned
  contracts); Phase 4 plan D2, D3, D10, P4-Q1, P4-Q7

## Context
Phase 4 brings data in over vendor APIs: about thirty connectors in this phase, more later. Each one pages through
records, resumes where the last sync stopped, backs off when the vendor asks, and says why a connection failed in
words S-03 can show. None of that should be written thirty times. The plan's D2 puts the HTTP work on dlt
(Apache-2.0), keeps the state in DCS, and asks for a spike first: can dlt's incremental cursors run on state we hand
in?

## Decision

### 1. Connector Spec v1 (`contracts/connector_spec.v1.json`)
A connector describes itself in one document, `spec.json`, beside its module. The panel draws S-03's form from it,
the acquire worker checks settings against it, and the catalog lists it. It holds:
- `connector` (an ID) and `version` (semver);
- `auth`: one or more ways to sign in. `oauth2` names a provider; the OAuth broker (P4-T5b) holds the app's
  client secret and the source's tokens. Key kinds (`api_key`, `api_key_pair`, `basic`, `bearer_token`) list their
  fields, each with `secret`, an optional `pattern` and `max_length`, and `help` for where to find them;
- `config_schema`: the source's settings as a flat JSON Schema object (text, numbers, booleans, lists of choices),
  `additionalProperties: false`;
- `streams`: name, title, primary key, cursor field (null: read whole every time), whether it is chosen by default,
  and how far back a first sync reads (`all`, `from_connection` or a number of days);
- `rate_limit` (strategy, requests per second, burst, whether the limit is per credential or per app), and
  optionally `hosts` (settings that hold an address the owner types, which the egress guard checks) and `webhooks`
  (which streams they feed and how they are signed).

`dcs_contracts.connector_spec.spec_errors` checks the schema and what a schema cannot: unique stream, auth and field
names, at least one default stream, a cursor for `from_connection`, at least one secret field for a key kind, a
setting's default that fits it, `hosts` that are address settings, webhook streams that exist. The schema is strict;
a new field is a new version (`contracts/README.md`).

### 2. The Protocol (`dcs_connector_sdk.types`)
`Connector` is §5.4's interface. `read(cfg, streams, state)` yields events in order:
- `RecordBatch`: one page's records and the page as received (`Page`: stream, sequence, status, content type and
  bytes; no URL, as a query string can hold a key), for the landing zone;
- `StateCheckpoint`: a stream's next state, once that stream is read to its end;
- `LogEvent`: a level, a code and a count, never a value.

The acquire worker writes what it was given, then keeps a checkpoint only after everything before it is committed,
so a crash re-reads from the last committed state. `ResolvedConfig` carries the settings, the chosen auth and its
credentials (left out of `repr`); only the acquire worker builds one (P4-Q7). Its `base_url` points a connector at
the vendor simulator in dev and CI. It comes from the deployment, never from a tenant.

A failed check or read gives a `CheckReason`: `unauthorized` (401), `forbidden` (403), `not_found` (404),
`rate_limited` (429 after every retry), `unreachable` (DNS, connection, timeout), `vendor_error` (5xx after every
retry, or an answer that is not what the API documents), `invalid_settings`, `blocked_address` (the egress guard,
P4-T4b). The vendor's message never leaves the connector, because it can echo what was sent.

### 3. dlt underneath, without its state
The spike (dlt 1.33.0) found:
- `RESTClient` and its paginators run on their own, and each page carries the raw `response`.
- The declarative `rest_api` source runs without a pipeline, and its `Incremental` takes our start value and
  filters by it. A second run asked for `from=<start>`, inclusive.
- With no pipeline, dlt keeps no state at all: the cursor it reached is lost. `response_actions` hooks see every raw
  response, and a 429 with `Retry-After` is retried by dlt's session.

So the SDK uses the parts of dlt that need no state:
- `RESTClient.paginate` with a paginator built from dlt's declarative config (`create_paginator`: `single_page`,
  `offset`, `page_number`, `cursor`, `json_link`, `header_link`, `header_cursor`), new for every read, because paginators keep
  their place;
- dlt's retrying session (`default_session`): 429 and 5xx retried with exponential backoff and jitter,
  `Retry-After` honoured, at most 5 attempts and 300 s between them, 60 s per request. (Amended by ADR-0126: the
  SDK's `Retrier` now does the retrying on dlt's session, with the same rules, jitter and a token per attempt.)

A connector subclasses `RestConnector`. It sets `id`, `version`, `BASE_URL` and a `RestStream` per stream (path,
JSONPath to the records, paginator, parameters with `{start}` and `{end}`, the cursor's kind and how the vendor
writes it: Unix seconds or milliseconds, ISO 8601, a date, or raw). It also says how it signs in (`auth`,
`headers`) and where a check asks (`CHECK`). Records arrive as the vendor sent them.

Two changes to dlt's defaults:
- An error status is raised as an `HTTPError` holding the response, which dlt's retry reads, with a message of the
  status alone. dlt's own handler can quote the body.
- Records missing from where the API documents them are a `vendor_error`, not an empty page, so a changed API
  does not look like a quiet day.

How the SDK runs dlt:
- dlt's anonymous telemetry is off (`RUNTIME__DLTHUB_TELEMETRY=false`).
- dlt's logger stays at WARNING whatever the environment says. At DEBUG it logs request headers and at INFO
  request URLs. Its warnings name settings and paths, never values.
- No dlt pipeline, destination or state file is ever created.

### 4. The cursor state is DCS's (`dcs_connector_sdk.state`)
A stream's state is its cursor (as received) and `boundary`: hashed keys (SHA-256 of the primary key values, 32 hex
characters) of the records at that cursor. A read asks for records from the cursor *inclusive*, so a record written
in the same second as the last one read is never missed. `CursorTracker`:
- drops records before the cursor (committed earlier) and records at the cursor whose key is in the boundary;
- keeps records whose cursor cannot be read, but they never move it;
- takes the highest cursor read, whatever order the vendor answered in.

Values compare by kind: integer, number (decimal), date-time (ISO 8601 or Unix; text without an offset is UTC) or
text. The boundary holds at most 10,000 keys. Past that, a record at the boundary may be read twice. Core loads by
source key, so it is updated, never doubled, and the read logs `boundary_full`. A full refresh ignores the state.
The state is JSON (`{"v": 1, "cursor": …, "boundary": […]}`); P4-T4b keeps it in `sync_state`.

### 5. Cassettes (`dcs_connector_sdk.cassette`, `dcs_connector_sdk.testing`)
CI never calls a vendor (§14.2). A cassette is a JSON file of interactions: a request (method, path, the query
exactly, the headers that must match) and its answer (status, headers, JSON or text), optionally repeating. It is
our own format, not vcrpy's:
- it replays on the session the connector reads with in production, so dlt's retries and paginators run as they
  will against the vendor;
- the vendor simulator (P4-T5b2, not P4-T4b as first written; ADR-0122) serves the same files;
- a recording is checked for credentials.

Synthetic cassettes are written from the vendor's reference and must say where (`reference`, P4-Q1); recorded ones
replace them later. `scrub_errors` refuses a cassette whose sign-in headers hold anything but the fake credentials
tests use. `ReplayAdapter` answers the first unplayed interaction that matches and says what never played. A miss
names the method, path and query keys, never a value. `testing.replay_session`, `cassette`, `interaction` and
`collect` are the helpers a connector's tests use.

### 6. Where it sits
`packages/py/dcs_connector_sdk` depends on `dcs_contracts`, dlt, requests, jsonschema and pyarrow only. import-linter
forbids every service, the vault, database drivers, boto3, Temporal and model SDKs (plan D3; the acquire worker
brings S3, the Control DB and credentials), and it sits in the "no LLM on the data path" contract (D4). Its unit
tests run in `make test`, the gate and CI with a 95% branch-coverage floor.

### 7. Landing, Bronze and the manifest (P4-T4a2)
What a sync writes, as local files the acquire worker uploads (it holds S3; the SDK does not).

**Landing** (`landing.py`): one `.jsonl.zst` per stream and sync, zstd through pyarrow. Each line is a page as
received: stream, sequence, status, content type and `body`, the answer's text exactly (`body_base64` when it is
not UTF-8). The pages hold everything the vendor sent, records read before included, so Bronze can be rebuilt
without asking the vendor again. No URL or request header is kept, as either can hold a key. The stored bytes'
SHA-256 is the manifest's `checksums.landing`. `read_landing` reads a file back and refuses lines it did not write.

**Numbers as written.** The SDK's client parses a page with `Decimal` for fractions, never `float`. So `1200.50`
stays `1200.50` and `1e5` becomes `1E+5`, as a JSON file's numbers do (ADR-0022). A cursor that is a fraction is
kept as its text, so the state stays JSON.

**Bronze** (`bronze.py`): `BronzeWriter.add` flattens a page's records by ADR-0022's JSON rules:
- nested objects become dotted columns, in the order first seen;
- a list in a row is a child table, its rows starting with `_parent_row`;
- a list of values gives a `value` column; a list in a list is one row with columns `1`, `2`, …;
- values are kept as received, and a column a record sets twice keeps the last value and says so;
- the file parser's limits apply (depth 64, 1,000 tables, 16,384 columns), with its reason codes.

Rows spill to local files, so memory stays flat. `finish` writes each table with the parse worker's layout:
`t001_<name>/part-00000.parquet`, text columns, `__dcs_row_number`, `__dcs_source_locator`, zstd, and the same
footer metadata (`dcs.bronze_version` 1, `dcs.parser` `<connector>/<version>`, `dcs.table`,
`dcs.source_locator`, `dcs.original_columns`), plus `dcs.stream`. The registry reads an API dataset as it reads a
file's.

Only the tables' place differs from a file's:
- a stream's table is named after the stream, and its children keep that prefix (`payments.refunds`), because one
  batch holds several streams. A file's top-level table is `data`, and its children drop it;
- a table's locator is `{"stream", "path": "$[*]…", "parent"}`;
- a row's locator is `page=<n>,path=$[<i>]…`: the page's sequence in the stream, then the record's place among that
  page's records as the vendor sent them (`RecordBatch.positions`). Records read before are left out, but they keep
  their places.

`tests/connector_bronze` checks that this holds. The same records, as a stream's pages and as an NDJSON file through
the parse worker, give the same tables, columns, header cells, values, row numbers, `_parent_row` and warnings:
Razorpay-shaped payments and records Hypothesis makes. It found the one other difference: a list under an empty key
at the top is the file's `data`, its fallback name, and the stream's `payments.`.

**The manifest** (`manifest.py`): `api_manifest` builds and validates Ingestion Manifest v1 with `channel: API`,
the connector and its version, the window, and the producer. As for a file, every Bronze table is an entry named
by its dataset ID, and the tables of a stream share its landing file. A stream's own table also carries the spec's
`primary_key` and `cursor_field`, and `state_after`: the cursor and hashed keys only, never a value. The registry
registers an API batch as it registers a file's (§5.12).

## Consequences
- A connector is mostly declaration: a spec, a stream table, and how it signs in. Paging, retries, backoff and
  resuming are the SDK's, tested once.
- Moving off dlt would mean replacing a client and its paginators, not migrating state: dlt never held any.
- A cursor kind or parameter format a vendor needs and the SDK lacks is a change to the SDK, with tests.
- The inclusive start re-reads the records at the cursor on every sync; the boundary drops them, at the cost of one
  page for most streams.
- The flattening exists twice, in the parse worker and in the SDK, which may not import a service. The parity suite
  keeps the two alike; a change to ADR-0022's rules changes both and the suite.
