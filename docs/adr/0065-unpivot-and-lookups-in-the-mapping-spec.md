# ADR-0065: Unpivot and lookups in the Mapping Spec (contract v2)
- Status: Accepted (P2-T5b2). Extends ADR-0044 (the Mapping Spec), ADR-0046 (the compiler) and ADR-0064 (the DSL's
  functions)
- Date: 2026-12-10
- Spec references: §6.4 (row-level rules, `lookup`), §17.2 (Mapping Spec); Phase 2 plan P2-T5b2; ADR-0043 (the DSL),
  ADR-0062 (dry runs), P2-T11 (replay from Bronze)

## Context
SPEC §6.4 names three things that a field's expression cannot express on its own:
- **A row filter**, for example dropping subtotal rows. This was already in contract v1 as `row_filters`, and the
  regex functions of ADR-0064 now let it be written.
- **`unpivot`**: wide columns become long rows (a sheet with a column per month becomes a row per month).
- **`lookup(dataset, key, value)`**: a value read from another dataset of the tenant, such as a ledger's group from
  a ledger list.

Both `unpivot` and `lookup` need something in the Mapping Spec beside the expressions: which columns to turn into
rows, and which datasets a lookup reads. Contract v1 forbids properties it does not name, so this needs a new
version of the contract (CLAUDE.md: an ADR and a version bump).

## Decision
### 1. Mapping Spec v2
`contracts/mapping_spec.v2.json` is v1 with two optional properties:
- `unpivot`: `{columns: [2 to 500 column names], name, value}`.
- `lookups`: `{alias: {dataset_id}}`, 1 to 10 of them. An alias is written like an entity name (`^[a-z][a-z0-9_]{0,39}$`).

`dcs_contracts.mapping_spec` checks a document against the version its `mapping_spec_version` names. A document
naming any other version is checked against the latest. It also checks that `name` and `value` differ from each
other and from the columns they replace, comparing names without case as SQL does.

v1 stays. The mapping worker keeps writing v1 until its proposer writes unpivots (P2-T6b). The compiler reads both
versions.

### 2. Unpivot
The unpivot runs before anything else reads the dataset. Each source row gives one row per listed column whose cell
is not blank:
- `name` holds the column's header and `value` holds the cell, both as text.
- The other columns are copied unchanged, and the listed columns are gone.

Row filters, the source key and every field then read these long rows. The rules:
- **The source key must read `name`.** Otherwise the rows made from one source row would share a key.
- **Two rows with the same key**: the later one wins, as before. "Later" now means by source row, then by column.
- **Locators**: each row's locator gets `,column="<header>"`, so a quarantined value can be found in its cell.
- **Checks against the dataset**: every listed column exists; `name` and `value` do not clash with a remaining
  column, ignoring case as DuckDB does; and neither starts with `__dcs_`.

The compiler builds the unpivot with `unnest` over parallel lists, not DuckDB's `UNPIVOT` statement. This gives
each row its column's position, which keeps the order and the choice between duplicate keys deterministic.

### 3. `lookup(alias, "key column", key, "value column")`
The result is text: the value-column cell of the lookup dataset's row whose key column equals `key`.
- **Matching**: keys compare after trimming spaces at both ends, and case matters. A blank key never matches.
- **Duplicates**: when the dataset has a key more than once and its rows disagree, the result is null. Some blank
  and some not counts as disagreeing.
- **Which data**: the alias names a raw dataset by ID, and a raw dataset is one batch. A replay therefore reads the
  same rows (P2-T11). The dataset must be committed and belong to the same tenant: `prepare` reads it through the
  tenant's own connection. A spec may look up its own dataset.

### 4. How a lookup compiles
- **The lookup table.** Each pair of a dataset and two columns becomes a table, made in the load's DuckDB from the
  dataset's Bronze before the entity queries run (`CompiledSpec.stage_lookups`). It holds each trimmed key once,
  with the value its rows agree on. `dcs_dsl.lookup_table` writes this query and `lookup_relation` names the table.
- **The value.** Each lookup's value is computed once per row in a query step of its own (`with_lookups`), and the
  expression reads it as a column. A lookup whose key reads another lookup comes after it.

Lookups are computed separately because of a measurement. DuckDB copies a helper's argument wherever the helper's
body uses it, and `parse_date` uses it about 26 times. Over 200,000 rows:

| `parse_date` over a lookup | Plan | Run |
|---|---|---|
| Lookup inside the expression | 2.5 s | 5.4 s |
| Lookup computed first, as a column | — | 0.25 s total |

Weights (ADR-0043) follow the same split. Where a lookup is read it weighs 3, as a column does. Its join (20) and
its key's weight count once each against the 10,000 limit.

Lookups compile the same way for DuckDB and Postgres: plain SQL over a table the caller provides. The shared
examples build that table from bound values in the same statement, so both engines run the lookup cases. The
property generator writes lookups too.

### 5. The transform worker
- It downloads the whole Bronze of each lookup's dataset, for loads and for dry runs alike: a dry run samples the
  dataset, never its lookups.
- Each lookup dataset gets the same check as the main one: its Bronze must be in the tenant's zone.
- One size limit, `fuel_lines.transform_max_bronze_mb`, covers everything a load downloads.
- The load's audit event lists the lookup datasets, and the compiled document (`mapping_spec.compiled`) lists the
  lookup tables and their queries.

### 6. The compiler's version stays `dcs_transform/1`
A spec without an unpivot or lookups compiles to exactly the SQL it did before. A test checks this.

## Consequences
- The proposer (P2-T6b) can write v2 specs that unpivot wide monthly columns. The model cannot propose a lookup until
  the prompt's next version describes it (`map_fields@v4`, P2-Q6).
- A lookup that finds nothing for a typed field is quarantined as `unreadable`, because the key was there. For a
  required text field it is quarantined as `required`.
- Lookup datasets count against the Bronze size limit, so a large master list can push a load over it.
- A lookup reads one batch. When the master list is exported again, the spec needs a new version to read the new
  batch. Whether lookups should follow their stream's latest committed batch is P2-Q8.

## Alternatives considered
- **Lookups as joins declared in the spec**, with expressions reading `alias.column`. Rejected: SPEC §6.4 names a
  function, and a join to a key that appears twice would add rows instead of giving null.
- **DuckDB's `UNPIVOT` statement.** Rejected: it gives no column position, so the order and the duplicate rule
  would not be deterministic.
- **The lookup subquery inside the expression.** Rejected after the measurement in §4.
- **A lookup that reads its stream's latest committed batch.** Not now: a replay would read different rows depending
  on when it ran (P2-Q8).
