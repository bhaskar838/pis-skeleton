# ADR-0167: Databases and DCS Bridge in the acquisition plan
- Status: Accepted (P5-T9). Carries out P4-Q11 and the plan's D11. Changes ADR-0129 §1 (the rules on the premises, and
  what "built" means). Builds on ADR-0144 (S-02), ADR-0145 (O-03), ADR-0154 and ADR-0156 (database sources, S-04),
  ADR-0164 (S-07) and ADR-0108 (H-01)
- Extended by ADR-0168: on the premises, a tool that goes by its exports has DCS Bridge as another way (a folder)
- Date: 2026-12-24
- Spec references: §5.2 (the Acquisition Router), §5.6, §5.9, §9 (O-03, S-02, H-01)

## Context
The router names the database and DCS Bridge for a tool, and until now it could offer neither: `BUILT` listed whole
channels, API and files. Both exist now, but not for every tool. This release reads Postgres and not MySQL, and Tally and
not QuickBooks Desktop, and each later task adds one. A list of channels would either hide Postgres or promise MySQL.

P4-Q11 also found that a cloud warehouse was sent to files, because the rules asked for a database only on the premises.

## Decision

### 1. The rules
After the API (unchanged, and still first), for a tool the catalog knows:

| Where it runs | What the catalog says of it | Channel | Options | Effort |
|---|---|---|---|---|
| On the premises | An adapter reads it: its own (Tally), or its engine's | BRIDGE | DATABASE when it has an engine to sign in to, FILE | HIGH |
| Anywhere else, or no adapter reads its engine | It keeps its data in an engine | DATABASE | FILE | MED; HIGH on the premises |
| On the premises | Neither | FILE | CONCIERGE | as before |

- Which adapter reads an engine is `ADAPTER_OF` (D10): `sql` for SQL Server, MySQL, MariaDB, Postgres and Oracle; `odbc`
  for Db2, Firebird, Informix and Sybase, through the driver on that computer; `files` for SQLite, which is a file and has
  no address, so its database is no option. MongoDB and the cloud warehouses have none.
- A `hybrid` entry (most engines) runs where the owner says. When they say nothing it goes to its database: most owners
  who can name their engine have it at a host. O-02's "on a computer at our place" sends it to the Bridge.
- A tool that keeps its data in somebody's engine is read there too: Matomo in MySQL.

### 2. Built is asked per tool, when the plan is read
`Known.reads(channel)` answers it from what is installed: the API's connector, the engine's connector (an active
`connector_version` with the engine's ID and a `database` block), an adapter S-07 makes sources of
(`BRIDGE_ADAPTERS`, today `tally`), and files always. A plan item then says:

- `available`: the channel and the options that can be used now, best first; `["FILE"]` when there is no other;
- `offered`: the first of them, and `built`: whether the channel itself is among them;
- `connector_id`: the app's connector, or the database's when DATABASE is available.

These are worked out on every read and never stored. A plan made today offers MySQL the day its connector ships, and an
entry the operator turns off is offered as files again. The channel and the options stay as the plan recorded them,
until the owner lists the tools again.

### 3. O-03, S-04 and S-07
O-03's button leads to S-03, S-04 (`/sources/new/database/<connector>`), S-07 or the upload centre, by what is offered.
The tool's other ways are links when they can be used, and plain words when they cannot. **Mark done** shows wherever
files are one of the ways, since a person who uploads instead has nothing else to tick.

S-04 and S-07 take `?plan=<item>` as S-03 does: the source connected there ticks the item, best effort. A channel that
cannot be used yet is "not available yet", no longer "coming later": some engines are on no phase's list.

### 4. S-02
A catalog entry says `database` (the engine's connector, once shipped) and `bridge` (the adapter, once S-07 offers it),
beside `connector`. S-02 offers the first it finds: Connect, Connect the database, Read it with DCS Bridge, or Upload its
exports.

### 5. H-01
A paired computer that DCS has not heard from for `wheels.bridge_offline_notify_hours` (24) is `overdue`: the same limit
after which people are told. H-01's Sources tile says how many are, after a source that failed or needs a sign-in, and
"Needs your attention" names each with the time it was last heard. A computer that is merely off is not news: an office
switches its computers off every night, and a warning each morning teaches people to look past the next one. S-07 shows
the state of the moment.

## Consequences
- P5-T1c to T1f need nothing here: a connector that ships is offered. P5-T5b and T5c add `sql` and `odbc` to
  `BRIDGE_ADAPTERS` once S-07 makes sources of them; a test holds it equal to the adapters control-api knows.
- `available` and `overdue` are new response fields; nothing was removed.
- The browser (P6) will need its own line in `Known.reads`.

## Alternatives considered
- **`BUILT` gains DATABASE and BRIDGE** (the plan's words). A MySQL owner would be sent to a page that does not exist.
- **Store what is offered with the plan.** It would be wrong from the next release on, for everyone who made a plan before.
- **Decide the channel again on every read as well.** The plan is what the owner was shown and agreed to; a channel that
  changes by itself is a surprise. Listing the tools again does it.
- **An "offline" warning after three minutes on H-01.** See §5.
