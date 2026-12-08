# ADR-0051: The Model explorer's reads of core (D-07)
- Status: Accepted (P2-T13a)
- Date: 2026-12-08
- Spec references: §6.3 (the CBM and its common columns), §8.2 (TenantContext), §8.3 (roles), §8.6 (sensitive
  identifiers), §9 (D-07), §10.2 (`GET /v1/core/{entity}?filters`, `GET /v1/core/{entity}/{id}`); ADR-0041 (the
  CBM as code), ADR-0045 (deterministic core IDs), ADR-0046 (the loader, SCD-2 versions), ADR-0021 (datasets in
  data-api)

## Context
Milestone A ends with rows in D-07: a person browses what the mapping loaded into core. §10.2 names two routes and
says "filters" without a syntax. The page also needs the list of entities. Phase 7 adds the graph view; this ADR
covers the tables and the record detail only.

## Decision
### 1. Three routes in data-api, permission `studio:read`
Each goes through `TenantDep` and reads the tenant's own database as `<tenant>_ro`, as the dataset routes do.

| Route | Returns |
|---|---|
| `GET /v1/core` | The CBM entities the tenant's database has, in the model's order: label, area, kind, description, their columns, and the count of live rows. Also the common columns every entity can be filtered on |
| `GET /v1/core/{entity}` | A page of the entity's live rows (`limit` 1 to 200, default 50), with `filter`, `include_deleted` and `cursor` |
| `GET /v1/core/{entity}/{record_id}` | One record: values, `attributes`, `source_refs` with the dataset each came from, lineage, and its versions |

- **Live rows** are the current version of each record (dimensions) and not deleted in the source.
  `include_deleted=true` adds the deleted ones. A record's own page shows it either way, with a notice.
- The page and the record carry the entity and its columns, so each web page needs one call.
- An unknown entity, a record of another entity and a record in another organisation are all `404`.

### 2. The CBM decides every name; values are bind parameters
- The entity must be one of `dcs_cbm.entities.CBM`. The columns come from the CBM too, intersected with the
  columns the tenant's table actually has (a catalogue query). A tenant not yet migrated to a newer CBM version
  gets the columns it has, not an error. An entity whose table is missing is `404`.
- **Never returned:** a secret field's encrypted value and keyed hash (`Column.api` false, §8.6). Its last
  characters (`_hint`) are returned, as personal data.
- **Personal data is returned** to `studio:read` roles (owner, admin, data manager, analyst), as Bronze rows already
  are in D-02. The page marks those fields "Personal data". Masking by role belongs with the governance settings
  (G-05, P9).
- Values travel as JSON:
  - numerics as strings, so every digit is kept;
  - dates and times in ISO 8601;
  - money in minor units, with the row's `currency` next to it.

### 3. Filters: `filter=field:operator:value`, repeatable
- `field:null` and `field:not_null` take no value. Only the first two colons separate, so a value may contain colons.
- At most ten filters. A wrong one is `400 bad-filter`, naming the field and the operator, never the value.

| Field type | Operators |
|---|---|
| text | `eq`, `ne`, `contains` (case-insensitive; `%` and `_` are plain characters), `null`, `not_null` |
| enum, bool, country, currency, ref | `eq`, `ne`, `null`, `not_null` (the value must be one of the enum's values, `true`/`false`, a code, a record ID) |
| integer, money (minor units), decimal, date, timestamp | `eq`, `ne`, `lt`, `le`, `gt`, `ge`, `null`, `not_null` |
| common: `batch_id` | `eq` (the rows a load wrote) |
| common: `src_created_at`, `src_updated_at`, `dq_score` | as their types |

- `ne` keeps rows where the field is empty (`IS DISTINCT FROM`).
- A timestamp without a zone is read as UTC.
- `GET /v1/core` lists each column's operators, so a client never guesses.
- Secret fields and derived columns (base-currency amounts, the exchange rate, hints) cannot be filtered.

### 4. Order and pages
- Rows come in ID order, with the last ID as the cursor. The unique index on current IDs serves it. Core IDs are
  hashes of the source identity (ADR-0045), so the order is stable but carries no meaning.
- No sorting by a field and no filtered totals yet. The index counts every entity's live rows.

### 5. A record
- **The current version.** A fact has only one row.
- **`source_refs`** come as the loader wrote them: source, stream, the record's key in the source. Each also gives
  the dataset with that source and stream in the version's batch, when it is still registered. The page links to
  D-02, the rows as received.
- **`attributes`:** the source fields kept without a CBM field.
- **Lineage:** batch, pipeline version, when loaded, quality score, the source's own timestamps.
- **`versions`:** each SCD-2 version's validity, batch, pipeline version and load time, newest first (at most 100).
  Earlier versions' values are not served.

### 6. Page D-07 (`/studio/model`)
- **The index.** Every entity with its area, record count and description. It refreshes on `core.dataset_loaded`.
- **An entity's records.**
  - Up to seven business columns that have a value on the page.
  - A record's first text value as its title.
  - Refs link to the record they point at; money is shown in the row's currency.
  - A filter bar offers the operators the API lists for each column. The filters live in the address (shareable),
    each as a chip that removes it.
  - A toggle shows records deleted in the source.
  - A refused filter shows the API's reason above the table.
- **A record.** Its values, where it came from, the kept source fields, and its versions.
- **Navigation.** "Business model" under Data Studio.

## Consequences
- The Milestone A slice can be seen end to end: upload, then the datasets, then the mapping (fake model), then the
  rows in D-07.
- **A new CBM entity or field appears in D-07 without code changes**, once the tenant's database has it.
- **`data_api` depends on `dcs_cbm`**: the model, not its migrations. It stays inside import-linter D4 (no model
  gateway or LLM SDK on the data path).
- **The isolation suite** classifies the three routes. `{entity}` is a selector, not an object ID: with A's
  organisation, `GET /v1/core/person` answers with A's rows, and B's record ID is `404`. Its leak check for the word
  "secret" now matches whole words, because the CBM's own field `secret_value` is not B's data.

## Alternatives considered
- **Filters as one query parameter per field** (`?gender=female`): no operators, and field names could collide with
  `cursor` or `limit`.
- **Read `engine_api_v1` instead of core:** the views leave out personal data and lineage, which this page is for.
  They are the tools' surface (§11.2).
- **Order by load time:** a load writes all its rows with the same time, and there is no index for it. The order
  would still be the ID within a load, at the cost of a sort on every page.
- **Count the filtered rows:** a count on every page costs a scan as tables grow. The index's counts are enough for
  now.
