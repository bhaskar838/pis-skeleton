# ADR-0178: Sources of databases in an office
- Status: Accepted (P5-T5b2). DCS's side of ADR-0177 (the agent reads databases). Builds on ADR-0152 (how DCS reads a
  database), ADR-0154 (database sources), ADR-0160 §7 (jobs), ADR-0164 and ADR-0168 (machines as sources). Changes the
  options of ADR-0167 §1 and one sentence of ADR-0177's consequences
- Date: 2026-12-25
- Spec references: §5.6 (databases), §5.8, §5.9 (S-07); Phase 5 plan D2, D10

## Context
The agent can say what a database in the office holds and read its tables. DCS has to make a source of that: the owner
chooses tables, DCS says from where to read each, keeps what comes, and knows next time how far it got.

All of this exists for a database DCS signs in to itself. The danger is a second one beside it: two ideas of when a
table is read whole again, of which rows were read before, of what a stream is called. A record's ID in core is made
from its source, its stream and its key, and a table's state decides what is asked for next. If the two differ in the
least, a table is read wrongly in one of them and nobody notices.

## Decision

### 1. One reader, run twice over a table that is not there
`dcs_connector_sdk.sql.reading.TableReader` decides how a table is read: where a snapshot goes on, when a table is read
whole again, how far back an increment looks, which rows it has seen, what state is kept. It asks a table object for
rows. `acquire_worker/tables.py` gives it two others:

- **to plan:** a table that has no rows and notes what it is asked for. What it noted is the job (`ReadTable`): the key,
  the cursor, `since`, the position to go on from, the limits;
- **to read:** a table over the answer the machine sent. The reader runs again with the same state, limits and moment
  (the run's start), and gives the rows and the state to keep. If it asks for anything but what the job said, what DCS
  kept of the table has moved since, and the table fails rather than have rows of another place counted as these.

So the agent decides nothing about how a table is read, and DCS has one place that does.

### 2. A sync
The same `SyncSourceWorkflow`, with two steps of its own:

1. **What does it hold?** (`bridge_ask`, `bridge_wait`) A sync begins with `DiscoverTables`: a job names a key and a
   cursor by what the database has now, not by what it had when somebody last looked. It is also the job that waits for
   the night (ADR-0164), and the tables' jobs share its hours and its deadline.
2. **The tables** (`acquire.bridge_tables`). A `ReadTable` job per chosen table. At most two wait at a time: the machine
   never waits for DCS, and few are given up when it stops.
3. **One batch** (`acquire.bridge_extract`). The answers go through landing, Bronze, checkpoints and the manifest as a
   database's do (`batch.py`, moved out of `acquire.extract` so that both use it). A retry reads again only the tables
   the last attempt had not stored.

The manifest says `DATABASE`, and the connector is the engine's. The parser, the profiler, the mapping and the carrying
of a mapping to the next sync (ADR-0120) need to know nothing of the way the rows came.

**What fails:** a table that cannot be read fails alone and the run is partial, as everywhere. What ends the machine's
work (it is offline, paused, or its owner took the database away or stopped the job) ends the tables still to come. A
run whose tables were all stopped on the computer is `cancelled`, not failed.

**Reasons:** those about the machine are its own (`agent_offline`, `resource_not_offered`). Those about one table are
said as DCS says them of a database it signs in to (`not_found`, `forbidden`), so S-08 explains a table one way.

### 3. A machine is not trusted
What it sends is what the protocol says it is, or it is `broken_answer` and nothing of it is kept:
- a catalog with a table twice, a key or a foreign key of columns that are not there, or too much of anything;
- a row that is no object of texts, whole numbers, booleans and nulls; two rows with different columns; a row without
  the key or the cursor; more or fewer rows than the answer says;
- an answer that stopped and does not say where.

The connector's own bugs were found by the same rules: a cursor that is not a number (`NaN`) is no longer kept as a
state.

### 4. The source
Channel `bridge`, `config.adapter` `sql`, `catalog_id` the engine of the resource, whose connector's spec says how
tables become streams. `config.tables` is what a database source's is (ADR-0154). An engine whose connector this release
does not ship cannot be chosen.

- `POST /v1/sources/{id}/discover`, `GET .../tables[/{stream}]` and `PATCH` with `tables` work for it as for any
  database. A machine that is offline or paused is said at once, with what was found before.
- `/check`, `/certificate`, `/key-pair` and `/ssh-host-key` do not: DCS does not sign in. It is told neither where the
  database is nor who signs in to it.
- Until tables are chosen nothing syncs. After that it syncs once a day at night, as Tally does, since it is somebody's
  working machine; the owner may say otherwise.
- **One source reads a database** (`database-already-read`).
- **Another machine, or another database of the same engine there,** may take its place, when a computer is replaced.
  Its tables are found again and read whole, since DCS cannot know whether it is the same one. Not while a sync runs.

### 5. The pages
S-07 has *Read this database* beside what its owner allowed, and then leads to S-08's Tables tab, which is the one every
database has. S-04 says of an engine that DCS Bridge reads one in the office. O-03 offers DCS Bridge for a tool that
keeps its data in such an engine.

Which engines that is (`catalog.BRIDGE_ENGINES`: PostgreSQL) is written once in control-api; the page has a copy, and a
test holds the two together.

## Alternatives considered
- **The agent keeps the state:** it would need no plan from DCS. A replaced computer would then lose how far DCS has
  read, and the rules of §1 would exist in Go too.
- **One job for all tables:** simpler to wait for. One slow table would hold back what the others already sent, and one
  that fails would have to be told apart within an answer.
- **A connector over the Bridge** (`TableConnector` with a remote `open`): the acquire worker would hold a session open
  to a machine that sleeps, rests in office hours and loses its line. Jobs exist because that does not work (ADR-0160).
- **Each table a file, as Tally's answer:** the file pipeline knows no key, no cursor and no changed rows.

## Tests
- `test_tables.py`: the plan and the reading against `TableReader` on SQLite, a state from every place; every broken
  answer.
- `test_table_syncs.py`, `test_table_workflow.py`: the jobs, two at a time; a machine that goes away; a retry that takes
  up what was stored; a run cancelled on the computer.
- `test_database_sources.py`: the source, looking, choosing, the night, a machine replaced, who may do what, and nothing
  of it for another organisation.
- `tests/bridge/test_database_core.py`: agent, relay and every worker, from a real PostgreSQL to core, with the very
  records DCS's own connector makes of the same shop, and a second sync of what changed.

## Consequences
- ADR-0177's first consequence is over: S-07 has *Read this database*.
- A table is read at most once a sync, up to the panel's rows; a large one takes several nights to come in, as with any
  database. Nothing is lost between them.
- M-04's figures of a connector leave these sources out: when one fails, it is the machine far more often than the
  connector. M-06 has the machines.
- MySQL, MariaDB, SQL Server and Oracle need their driver in the agent (P5-T5b3), and then an entry in `BRIDGE_ENGINES`.
  The protocol says of no column that the engine itself moves it at every change (SQL Server's `rowversion`): DCS will
  tell it by its type.
