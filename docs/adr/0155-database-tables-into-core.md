# ADR-0155: Database tables into core
- Status: Accepted (P5-T7a). Builds on ADR-0045 (core IDs), ADR-0050 (the mapping step), ADR-0120 (carried mappings),
  ADR-0152 and ADR-0154 (database sources)
- Date: 2026-12-24
- Spec references: §6.4 (mapping), §6.5 (core), §7.3 (assessment); Phase 5 plan, P5-T7a

## Context
A database source's batches reach Bronze like an API's (ADR-0154), but its tables are the owner's own: no template
knows them, so the rules, the model and a person map them, as they map a sheet. Three things differ from a sheet. The
database says which columns tell a table's rows apart, where a sheet leaves it to be guessed. The same table comes
again with every sync. And nearly every table keeps when its rows were written (`created_at`, `updated_at`).

## Decision

### 1. The table's own key makes the record's identity
The batch's manifest names each stream's key: a database table's primary key (or the columns the owner named and the
sync found unique), an API stream's record key. The mapping step reads it (`Dataset.key`) and writes the source key
from it: `trim(col("id"))` for one column, `hash_id(col("order_id"), col("line_no"))` for several.

- It goes before what the headers and the counts suggest, and the model cannot replace it. A person still can.
- A template for a known system keeps the key it was written with. A template any export may match (`invoice_register`,
  `customer_list`) takes the table's key instead of a header's.
- A child table, a file's sheet and a table with no key have none, and are keyed as before.

### 2. Later batches carry the table's mapping
ADR-0120 applies to channel `DATABASE` as it stands. One rule is added for both channels: **when the source now names
another key than the mapped batch's, the mapping is not carried** (`Root.rekeyed`). Core's IDs are made from the old
key, and two rows may now share it, so one would silently overwrite the other. The dataset is mapped afresh and waits
for a person, with a note that says so. A restore never carries such a mapping either.

### 3. When a row was written is no other thing's time
The classifier lets a row create other records it holds data of (`also_creates`). A customer's `created_at` and `city`
made it an order placed that day and sent to that city. Columns that hold when the row itself was written
(`src_created_at`, `src_updated_at`) no longer feed another record: one that needs them for a required field is not
created, and one that does not is created without them. The row's own entity reads them as before, so an orders table
with only `created_at` still says when each order was placed. The corpus benchmark is unchanged by this
(`tests/mapping_benchmark`, no new recorded run).

### 4. The parser family
A table's Bronze says `postgres/1.0.0`, so a template can be bound to an engine as it is to a connector. None is: an
engine says nothing of what a table holds. Templates for known products' databases would match by their columns.

## Consequences
- Orders, invoices and payments tables with ordinary names load with no one's help; the integration test takes them
  from a real Postgres to core, and Revenue by Month goes from locked to offered.
- **A status in the owner's own words waits.** A value the CBM does not know (an order `completed`, an invoice `open`)
  fails the dry run, as it does for a sheet, and a person says once what it means. Later syncs carry the answer.
- **A row that names its parent in another table waits.** An order's lines need their order, which is another table's
  row, and a spec writes references only to records it creates. This is the corpus' own limit (P2-Q10) and Phase 7's
  work, but a database declares its foreign keys, which would make the reference exact: P5-Q10. *Since ADR-0193 such a
  table is linked by its foreign keys and loads.*
- A customer list the rules and the similarity disagree on waits for a person, as a sheet does.
- Core IDs of datasets mapped before this decision do not change: their mappings stand and are carried.

## Alternatives considered
- **Leaving the key to the guess:** right most of the time. A business code beside a surrogate key is unique until the
  day it is reused, and then two records become one.
- **The key as a stronger hint among others:** the database enforces it; nothing outranks that.
- **Refusing the load when a key changes:** the batch is good, only its mapping is in doubt, and a person can settle it.

## Tests
- Unit: the key from the manifest in Bronze's names, before the headers, the model and the open templates; a rekeyed
  table mapped afresh for review; a customer table that is not an order.
- Integration: carry across database batches and its refusals (`dcs_transform/tests/test_replay.py`); the whole way
  from connecting a Postgres database to the changed assessment and a second sync
  (`tests/connector_templates/test_postgres.py`).
