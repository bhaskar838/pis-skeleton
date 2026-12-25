# ADR-0180: Sources of Access files and ODBC data sources
- Status: Accepted (P5-T5c2). DCS's side of ADR-0179 (the agent reads through ODBC drivers). Builds on ADR-0178
  (databases in an office). Amends Connector Spec v2 (ADR-0152), which no release has carried yet
- Date: 2026-12-25
- Spec references: §5.6 (databases), §5.8, §5.9 (S-07); Phase 5 plan D2, D10

## Context
ADR-0178 makes a source of a database on a paired computer: the owner chooses tables, DCS plans each read with the
connector of the database's engine, and what comes lands as any database's. An Access file or a data source of an ODBC
driver is read by the same jobs and answers in the same form. Two things are missing: DCS ships a connector for each
engine, and there is none for "whatever a driver on that computer reads"; and everything in DCS that asks "is this a
database in an office" asks for the adapter `sql` by name.

## Decision

### 1. A connector that connects nowhere: `odbc`
`dcs_connector_sdk.sql.odbc.Odbc` has a spec and no driver. The spec says how the tables an agent found become streams
(`dbo` and `public` are the namespaces an owner need not see), and its ID and version are what the batches carry, as
the Postgres connector's are for a PostgreSQL the agent reads. It is in the SDK and not in `connectors/`, for it has
neither a vendor nor anything to test against one.

One connector for all drivers, not one for each database behind them. What a source is called, how its tables are
chosen and how they are read do not depend on it, and the agent alone knows which driver answered.

**Connector Spec v2 is amended for it**, by three rules that go together:
- `odbc` is an engine;
- `auth` may be empty, and `snippet` left out, only where `networks` is `["bridge"]` and nothing else. The owner signs
  in on the computer, and DCS never learns how; there is no server on which to make a user for DCS.

Version 2 is not in a release, so its version stays (as with the amendments of ADR-0171 to ADR-0175).

### 2. What nobody signs in to is no source of DCS's own
A connector whose spec has no `auth` (`connector_spec.on_the_machine`) is refused wherever a source would be made that
DCS reads itself: `GET /v1/connectors` does not list it, `POST /v1/sources` answers 422 and names the Bridge, and the
acquire worker's registry gives none for the channel `database`. It is only ever found through a paired computer.

### 3. The adapters whose sources are tables, in one place
`dcs_contracts.workflows.TABLE_ADAPTERS` is `sql` and `odbc`. control-api, the acquire worker and the web ask for it
instead of for `sql`: the tables of a source, its state, its schedule, one source for each resource, reading again after
the computer changed. A source on `sql` still names its engine's connector (`catalog_id`), and one on `odbc` always
`odbc`.

### 4. The catalog
A system whose adapter is `odbc` is offered through the Bridge as soon as the deployment has this release: Firebird,
Informix, Sybase, IBM i, and Microsoft Access, which is new in the catalog. An owner who looks for the program they work
with, and not for Access, is still told what the catalog says of that program.

### 5. Words
The pages say *file or data source* where a database has a server. Two reasons are of ODBC alone: no driver for it on
that computer (with what to install: Office's or Microsoft's free Access engine), and one that cannot be opened.

### 6. A date kept with a time is a date
Access has one kind of date, which has a time, and programs on SQL Server and Oracle often use only that kind too. The
mapping rules let a date field (an invoice's date, a due date) read such a column only in a few fixed forms, not in ISO
8601, in which every database's values arrive. So an Access invoice lost its dates, and with them the template that
knows invoices, and waited for a person. Now the field gets **the day in the business's own time zone**:
`local_date(parse_datetime(col, "ISO 8601", zone), zone)`. A value without an offset keeps the day that is written; one
with an offset gets the day it was where the business is. It is as sure as the fixed forms are (0.9). A country with
several time zones keeps the limit that times there have, and a person looks.

It is a rule for every source, not only for these. The corpus was measured again: one more table is classified right by
the rules alone, no floor moved, and `calibration.json` is fitted anew.

### 7. A stand-in for Access' driver, for tests of the whole way
The driver is Windows' and the tests of the whole way run on Linux. The agent built with the tag `odbcstandin` has one
part changed: what opens an Access file opens a SQLite one, with `internal/odbc/odbctest`, which answers as sparingly as
Access' driver does. It is a build tag and not a setting, so no agent that is installed can be told to do it.

## Alternatives considered
- **A connector each for Access, Firebird, FoxPro ...:** the same spec many times, and a data source set up by somebody
  years ago often does not say which it is.
- **No connector, and special cases for `odbc`:** the reader, the manifest and the registry all start from one.
- **A sign-in of type "none" in the contract:** every form and every check for a credential would have to know it.
- **Take Access files as files** (ADR-0168) and nothing else: a program that keeps its file open all day never has one
  that holds still.

## Tests
- `test_connector_spec.py`: a spec without `auth` or snippet is refused where anything but the Bridge reaches it.
- `test_connectors.py`, `test_table_syncs.py` (acquire worker): no such source of DCS's own; a data source's tables are
  asked for, read and kept as a database's.
- `test_database_sources.py`, `test_acquisition.py` (control-api): made, its tables chosen, one source for each, never
  through the form for databases; what the catalog offers.
- `test_classify.py`, `test_rules.py` (mapping worker): the day of a date kept with a time, with and without a zone.
- `tests/bridge/test_access_core.py`: a shop's Access file, through the real agent (with the stand-in), the relay and
  every worker, to invoices, orders and payments in core; the next sync reads what changed.

## Consequences
- An Access file's tables have streams with a hash in the name (`order_details_...`), because people write names with
  capitals and spaces. The pages show the table's own name.
- A new kind of database that only ODBC reads needs no code: an entry in the catalog, if its name should be found.
- A date field that was left out of a mapping before stays left out: a mapping a person accepted does not change by
  itself. A new sync of a table whose version is still a draft makes a new one.
- The agent tells DCS which driver and version it found only in its own log on that computer. If support needs it, it
  becomes a field of the protocol.
