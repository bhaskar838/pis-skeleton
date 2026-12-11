# ADR-0071: The Mapping Workbench API: versions, expression checks and completions
- Status: Accepted (P2-T13b1; the routes read with `mapping:read` since P2-T13b2a, held by the same roles as
  `studio:read`). Builds on ADR-0043 and ADR-0064 (the DSL), ADR-0044 (spec versions), ADR-0062 (dry
  run summaries) and ADR-0063 (review items and decisions)
- Date: 2026-12-11
- Spec references: §10 (`GET /v1/mappings`, `GET /v1/mappings/{datasetId}`, `POST /v1/dsl/validate`), §12 D-03 (the
  Mapping Workbench) and D-04 (the review queue), §0 rule 4 (LLM output is a spec only); Phase 2 plan P2-T13b

## Context
The Workbench (D-03) shows a dataset's columns next to the CBM fields its mapping fills. A person reads the versions,
edits an expression, dry-runs it, then accepts or rejects. The review queue (D-04) lists versions waiting for a
decision. Both need to read versions. The editor also needs to check an expression as it is typed, and to suggest what
can come next.

Three constraints shape this:
- **data-api never writes** (ADR-0063). Edits, dry runs, decisions and replays go through control-api, which starts
  workflows on the workers' queues.
- **The DSL lives in Python.** `dcs_dsl.check` is the type checker the compiler uses. A second checker in TypeScript
  would drift from it.
- **A spec holds no values.** Specs hold column names, CBM field names and expressions. Dry run summaries hold counts,
  reasons and column names (ADR-0062). The routes below return nothing else.

§10 names `GET/PUT /v1/mappings/{datasetId}` as one resource, but data-api cannot serve the `PUT`. The read side is
here; the `PUT`, the live dry run and the replay start are control-api's (P2-T13b2).

## Decision
### 1. Reading versions (data-api, `mapping:read`)
- **`GET /v1/mappings`** lists the active organisation's versions, newest first.
  - Filters: `status` (one of the five) and `dataset_id`.
  - Paging: a cursor over `(created_at, id)`, at most 200 a page.
  - Each item is a summary: status, target entity, `also_creates`, confidence, proposer, `auto_acceptable`, whether
    its dry run passed, and who decided it and when.
- **`GET /v1/mappings/{dataset_id}`** is what the Workbench opens with:
  - the dataset (name, stream, row count, columns as profiled);
  - every version, newest first;
  - which version is live (`AUTO_ACCEPTED` or `ACCEPTED`; at most one, by the table's unique index);
  - one version in full: its spec document and its dry run summary. This is the latest version, unless `?version=n`
    names another. An unknown version is a 404.

Both read the tenant database as `<tenant>_ro` through `TenantContext`. Another organisation's dataset or version is
not found. The isolation suite attacks both with tenant B's IDs.

### 2. Checking one expression (data-api, `mapping:read`)
`POST /v1/dsl/validate` takes:
- `dataset_id`;
- `expr`, at most 4,000 characters;
- the field it fills: `entity` and `field`, a CBM field, `attributes.<key>` or `source_pk`;
- the spec's `unpivot` and `lookups` (alias → dataset ID), when it has them;
- optionally `at`, the cursor.

The route types the expression with `dcs_dsl.check`, exactly as the compiler does:
- **Columns.** The dataset's columns, as text. After an `unpivot`, they are the columns it keeps plus its name and
  value columns, in the compiler's order (a test pins the two together). Columns starting with `__dcs_` are the
  loader's own and are never offered.
- **Lookups.** Each alias's dataset must be the organisation's own. Otherwise the route answers 422 `dsl-lookup`.
- **The field.** Its type comes from the CBM through `for_field`. A ref field's whole expression is `ref(entity)`, and
  it fits only the entity the field points to.

The answer says:
- whether the expression is valid;
- the type it gives and the type the field needs;
- its weight against `MAX_WEIGHT`;
- the first problem, with its line and column.

An expression that does not type is a 200 with `valid: false`. A field or entity the CBM does not have is a 422
`dsl-field`, because the editor asked about something that does not exist.

The route evaluates nothing: it parses and types, and the 4,000-character limit bounds that work. What only the
whole spec can show is checked when a version is saved or dry-run: keys, enum values, secret columns and refs to
entities the spec creates.

It is a `POST` only because of its body; it reads.

### 3. Completions
`dcs_dsl.catalog` lists all 29 functions with a signature and a one-line summary. `complete(text, at, columns,
lookups)` reads only the text before the cursor, so an unfinished expression still gets suggestions. `at` counts
UTF-16 units, as the browser does.

A forward scanner tracks open brackets, the argument index and an unfinished string. The suggestions depend on where
the cursor is:

| Where the cursor is | What is offered |
|---|---|
| Inside `col("…` | The row's columns |
| `lookup(alias, "…` (key column) and `lookup(alias, key, value, "…` (value column) | That lookup's columns |
| `lookup(` first argument | The declared aliases |
| `cast(x, …` | The DSL types |
| The locale of `parse_amount`, the region of `phone_e164`, the zone of `parse_datetime`, the unit of `date_trunc` | The values that function accepts |
| Anywhere else | Function names (inserted with their `(`) and `true`, `false`, `null` |

Matching is a case-insensitive prefix, with an exact match first, at most 50 suggestions. The answer's `start` says
which text a suggestion replaces.

### 4. Dependencies
data-api now depends on `dcs-dsl`. It is pure Python (Lark), with no model and no I/O, and it is already inside
import-linter's D4 boundary.

## Consequences
- The editor and the compiler cannot disagree about an expression's type: both call `dcs_dsl.check`.
- A function added to the DSL needs a `CATALOG` entry. `test_catalog.py` fails when one is missing.
- Each check is one small request. The editor (P2-T13b3) sends them debounced, not on every keystroke.
- `PUT`, the live dry run and the replay start come with P2-T13b2, in control-api, through workflows.
