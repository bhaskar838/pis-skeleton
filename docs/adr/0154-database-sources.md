# ADR-0154: Database sources
- Status: Accepted (P5-T2a). Builds on ADR-0152 and ADR-0153 (Connector Spec v2, the SDK's database layer, the
  Postgres connector), ADR-0117 (the acquire worker, sync state, the egress guard), ADR-0118 (a source's secret goes
  to the worker sealed), ADR-0126 (checkpoints), ADR-0148 (a drive's listing comes back sealed)
- Date: 2026-12-24
- Spec references: §5.4, §5.6 (direct database connectors), §5.11 (schedules), §8.8 (SSRF, credential theft);
  Phase 5 plan D1, D2, D4, P5-Q8

## Context
An owner whose data sits in a database gives DCS a read-only user, sees what the database holds, chooses tables and
has them synced. An API connector's streams are written in its spec; a database's are found by looking, differ per
source, and their names say what a business does. Its host is typed by the owner, so the egress guard must cover it.
And a table can take hours to read, where an API's page takes seconds.

## Decision

### 1. The source
Channel `database`; `catalog_id` is the connector's ID, as for an API. `config` holds the auth type, the settings
the spec's `config_schema` allows, and **the tables the owner chose**:
`{"stream": "orders", "cursor": "updated_at", "key": []}`, at most 200. `cursor` is the column changes are read by
(null: the table is read whole each sync); `key` names key columns for a table that has none. A source with no table
chosen does not sync (`no_tables`). The credential is stored as an API's is: sealed to the worker's transit key by
control-api, opened, checked against the spec and sealed with the tenant's key by the worker.

### 2. A connector per channel
Database connectors load from `dcs.database_connectors`, and each version is recorded in `connector_version` beside
the APIs'. `ConnectorRegistry.of(channel, id)` finds the connector of the source's own channel, so an API connector
never drives a database source or the reverse; a spec with a `database` block on an API's connector, and one ID in
both groups, stop the worker at start.

### 3. The way there
`egress.database_reach` puts the owner's host through the guard every session: resolved once, refused
(`blocked_address`) when any answer is private, link-local, the metadata address or otherwise special; the driver
connects to the checked address and verifies TLS for the name. TLS may be unverified only for a host the deployment
names in `acquire_private_hosts`, which staging and production refuse. SSH tunnels (P5-T2b) and uploaded CAs
(P5-T2c, ADR-0166: a CA, a pinned certificate, and a credential held to the host it was typed for) become other ways to
give the driver its `Target`.

### 4. Looking into a database
`DiscoverSourceWorkflow` (queue `acquire`) connects, reads schemas, tables, views, columns and keys (never a row, and
never a count: ADR-0152 §5) and keeps them as the source's one row in **`source_discovery`** (Control migration
0027), **sealed with the tenant's key** for `source_discovery:<source>`. Temporal carries counts and a reason code.
control-api opens the row for the person who may read the source, as it opens a drive's listing (ADR-0148).

- A look that fails writes its reason and time and leaves what was found before.
- One document holds 5,000 tables and 32 MiB before compression; the rest are left out and counted.
- A database with hundreds of schemas takes minutes: the workflow may take ten, control-api waits 45 seconds, and
  the page reads the row again until its time moves on. One look runs at a time per source; a second request joins it.
- `POST /v1/sources/{id}/discover` looks, so for a database it needs `sources:write` (an API's streams come from its
  spec and need `sources:read`); it is audited with counts. `GET .../tables` lists what was found and
  `GET .../tables/{stream}` one table's columns, for whoever may read the source.
- control-api opens a discovery in one thread of its own, one at a time: a large one is tens of megabytes, held once
  and never on the event loop.

### 5. Syncing
The same workflow, landing, Bronze, checkpoints and manifest as an API's sync, with these differences:

- **Read** by `DatabaseConnector.read`, a table at a time on one connection, under the panel's limits: statement and
  lock timeouts, page size, rows per table per sync, lookback, re-read and the largest value. The rate buckets are
  for vendors' quotas and are not used. Reading one table at a time is why the plan's "connections per source"
  setting is not needed.
- **Pages by weight.** A page is at most the panel's rows and aims at 64 MiB: the first asks for 1,000 rows and each
  next one is sized by what the rows before it weighed, so a table of documents does not fill the worker's memory.
- **The manifest** (channel `DATABASE`) takes each table's key and cursor from its state, since no spec lists them.
  Its window is `full` only when every table in it was read from its first row to its last in this sync, which is
  what deletions will be found against (P7).
- **State.** A table's state names the key and cursor columns its values are of (sync state version 2, ADR-0152 §6).
  When the owner chooses others, or the table's key changes, the values mean nothing and the table is read whole.
- **A table with nothing new** gets no batch, so nothing would commit its state: a snapshot the row guard stopped at
  the table's very end would stay a snapshot, and its changes never be read. The extract keeps the changed state of
  such a table itself. Nothing was landed, so nothing can be lost; a table that landed rows still moves on only after
  the registry committed them (ADR-0117).

A snapshot or an increment stopped by the row guard keeps the key values it stopped at in `sync_state` and the
manifest, in the organisation's own row and prefix, until the table is finished.

A sync's own counts name the tables chosen, in the run and in Temporal, as an API's name its streams. What was found
but not chosen is in neither.

### 6. Syncs have a queue of their own
The worker ran four activities at a time on one queue, so four long syncs held up every check, sign-in and list of
tables. Extracts now go to `acquire-syncs`, served by the same process four at a time; everything else shares
`acquire`, twenty at a time.

### 7. Schedules
Every 6 hours unless the owner chooses otherwise (`wheels.db_sync_minutes`, SPEC 5.11), with the same Temporal
Schedules, freshness, floor and cap on concurrent syncs as API sources (ADR-0125, ADR-0151).

### 8. Choosing tables, and changing the settings
- **A choice is checked against what the last look found** (409 `tables-not-found-yet` before the first): the table
  is there, a cursor is a column changes can be read by, a cursor needs a key, and key columns are named only for a
  table without a key. Problems are pointers and rules, never names. A choice the source already has is left alone, so
  a table out of reach today does not stop another from being added.
- **Key columns the owner names are tried before they are used.** Rows with an empty or repeated key would be skipped
  by a keyset read without a word, so each whole read asks first and fails that table with `key_not_unique`.
- **Changed settings may name another database.** Its cursors would then skip rows for up to a week. So `config`
  keeps when they changed (`settings_at`): the worker ignores states kept before it and reads every table whole, and
  the discovery is deleted until the owner looks again. The tables chosen stay chosen; one the new database lacks
  fails alone. Settings do not change while a sync is under way (409 `sync-running`), nor in the same request as the
  tables.
- The staff registry (M-04) shows an engine's connector versions and sync health as an API's; the staff rate per
  second is not offered, since no vendor's quota is spent.

## Consequences
- P5-T7a maps the tables into core; until then their datasets go to the mapping step like any other.
- S-04 (P5-T8a) is drawn from the connector's spec and these routes; S-08 gets a Tables tab.
- The other engines (P5-T1c on) need no worker code: a package with an entry point is enough.
- A discovery goes with its source, with the organisation, and whenever the source's settings change.
- An owner who corrects a host name keeps the tables chosen, and waits for one whole read of each.

## Alternatives considered
- **Table names in Temporal's result**, as counts are: history is kept for weeks and readable by operators.
- **Discovery at every page view:** slow, and a load on the client's database each time.
- **The tenant database for discoveries:** the acquire worker holds no tenant-database login (P4 D3).
- **Choosing tables before connecting:** owners mistype names; a list to choose from does not.
- **A semaphore for syncs on the one queue:** a busy replica would hold a sync another could run.
