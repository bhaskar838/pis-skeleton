# ADR-0193: Links between a database's tables
- Status: Accepted (P5-T14, P5-Q10). Amends ADR-0050 (what a reference may name), ADR-0155 (an order's lines wait) and
  ADR-0172 §3 (a document's lists); builds on ADR-0045 (core IDs), ADR-0068 (replay) and ADR-0072 (a person's decision)
- Date: 2026-12-26
- Contracts: Mapping Spec v3, Ingestion Manifest v2
- Spec references: §6.4 (mapping), §6.5 (core), §17.1, §17.2

## Context
An owner's database keeps an order in one table and its lines in another. A Mapping Spec could refer only to records the
same row creates (`ref(order)`), so the lines waited for a person, who could not load them either: an order line without
its order is refused. The same held for an order's customer and a payment's invoice, which loaded without either.
Line-level tools had no data from any database.

Phase 7 will find such links between any two datasets by comparing them. A database has no need of that. It declares its
foreign keys, and DCS already reads them when it looks at the database (ADR-0152, ADR-0171, ADR-0177). And a core ID is
made from the source, the stream and the row's key alone (ADR-0045), so the ID of the order a line belongs to can be
computed from the line's own `order_id`. Nothing has to be looked up or matched.

## Decision

### 1. `ref_of(entity, "stream", key)`
Mapping Spec v3 is v2 with one more form of reference: the record that a row of another stream of **the same source**
creates, the row whose source key is `key`.

```
order_id: ref_of(order, "orders", trim(col("order_id")))
```

- It is a field's whole expression, as `ref(...)` is, and no function of the DSL (`dcs_dsl.references`).
- The key must be **made as the other mapping makes its own**: `trim(col("id"))` there, `trim(col("order_id"))` here. A
  core ID is a hash of the key's text, so another way to write the same number would name nobody.
- The ID is computed, so it does not matter which table loads first. A key with an empty part refers to nothing.
- A reference to an employee, whose IDs are keyed (ADR-0069), is made with the same key.
- The columns of the key stay with the record's attributes: an ID cannot be read back.
- A spec without links is still written as v1 or v2.

### 2. The batch says which tables refer to one another
Ingestion Manifest v2 is v1 with a stream's `foreign_keys`: its columns, the stream they refer to and the columns there.
The acquire worker writes them (`dcs_connector_sdk.sql.links`) from the last look at the database, for the tables the
owner chose, whether DCS signs in to the database or the Bridge reads it. A foreign key is left out where it cannot make
an exact link: it names other columns than those the other table's rows are told apart by, or the two sides write a value
in different ways (a `numeric(10,2)` that refers to an integer).

A document's list (`orders-items`, ADR-0172) names the document it was in through `_parent_key`, in the same way. A batch
that has no foreign keys is written as v1, as those of files and APIs are.

### 3. The rules write the links, and only those declared
`mapping_worker.links` turns a foreign key into a reference once the other table has a mapping: that says what its row
becomes and how its key is made. The links stand above what the rules and the model propose, for the source declared
them and the others only read names.

- **Which field.** `customer_id` is an order's party. Where a table refers to two of a kind (a customer and a carrier) the
  column's name decides. What the names leave open waits for a person if the record means little without it, and is left
  out with a note if it does not.
- **No second record.** An order that names a customer by ID no longer creates one of its own from the row.
- **An undecided table.** While the customers' mapping waits for a person, the table's name says what it holds; if the name
  says nothing, only a reference the record cannot be without is written, and a person looks at it.

What merely looks like a foreign key gets no link: that is a person's word, or Phase 7's.

### 4. A table is mapped after those it refers to
All tables of a batch are mapped at the same time, each by a workflow of its own. One that refers to another still to be
mapped answers `WAITING`, and the workflow asks again, for about a quarter of an hour. Then it is mapped with the links it
can make. Of tables that refer to each other in a circle, only the later in the alphabet waits.

### 5. A person's decision reaches the tables that refer to it
The orders are usually accepted before a person has said what `users` holds. When a person accepts a version, in the same
transaction (`relink`):

- each live mapping with a foreign key to that table **that DCS accepted by itself** gets a next version, whose
  references follow the decision. Nothing but declared references changes. What a person accepted stays as it is;
- if references changed, or the records they name now get other IDs, core is rebuilt from the first batch concerned
  (ADR-0068, ADR-0072). The answer says so (`relinked`), and the Workbench tells the person.

### 6. A reference never points at a record that cannot be
A dry run names a link whose table makes no such record as a problem. A load that meets one, because the other table was
mapped anew in the meantime, leaves the reference empty and names it in the audit event (`broken_links`). A record that
cannot be without it is quarantined, as with any missing required value.

## Consequences
- From the shop database of the tests, order lines load with no one's help, each with its order; an order has its customer
  and a payment its invoice. The items inside MongoDB's orders and BigQuery's nested records load the same way.
- **A link may name a record that is not in core:** the owner did not choose the other table, or its mapping waits for a
  person. As soon as that table loads, the record is there under that very ID.
- Relinking costs a replay from the first batch concerned. It happens when a person accepts a table others refer to.
- No link is made, and the note or the attributes say what the column holds, where:
  - the foreign key names other unique columns than the other table's key;
  - the two columns are numbers of different scales;
  - it leads to another source: links are within one source only;
  - the driver names no foreign keys: Access' does not (ADR-0179), and an ODBC driver may not;
  - the source was last looked at before this release and is a PostgreSQL whose foreign key crosses schemas: its
    `Look again` ends that.
- MySQL and SQL Server compare text without regard to case, and a core ID does not: a text key written `ab-1` in one table
  and `AB-1` in the other finds nothing.
- A table mapped before its parent was chosen keeps its mapping. A person can add the `ref_of` in the Workbench, which
  checks it.
- A reference is not checked against the data in a dry run. Whether the record is there yet depends on which table loads
  first, and a check that passes or fails by chance is worse than none.
- Tally's vouchers and their lines are tables of a template, not of foreign keys (ADR-0163): P5-Q18.

## Alternatives considered
- **A lookup in the other dataset** (Mapping Spec v2's `lookups`): pins one batch of it, so a line synced today would miss
  an order synced last week.
- **A lookup in core at load time:** exact, but the tables would have to load in order, and each row would cost a question.
- **Leave it to Phase 7:** its matching is for tables that declare nothing, and gives a probability where this is certain.
- **Guessing from names (`order_id` and a table `orders`):** right most of the time; the other times it gives an order
  another order's lines, and nobody is told.

## Tests
- `packages/py/dcs_dsl/tests/test_references.py`, `packages/py/dcs_transform/tests/test_links.py`: the form, the shape of
  keys, IDs equal to those the other table loads, employees, blank and composite keys, links that no longer hold.
- `packages/py/dcs_connector_sdk/tests`: which foreign keys make a link, over every engine's type names.
- `services/mapping_worker/tests/test_links.py`: the references of six usual kinds of database (a shop, a wholesaler, a
  clinic, staff, documents, a pet shop), circles, a table that refers to itself, relinking.
- Integration: a line refers to its order whichever loads first, and after a replay
  (`dcs_transform/tests/test_replay.py`); the mapping worker's whole step, with a person's decision that reaches the
  orders (`test_end_to_end.py`); from a real PostgreSQL and MongoDB, and BigQuery's stand-in, to core
  (`tests/connector_templates/test_{postgres,mongodb,bigquery}.py`), and from an office's through the Bridge
  (`tests/bridge/test_database_core.py`).
- The mapping benchmark (`tests/mapping_benchmark`) is unchanged: files declare no foreign keys.
