# ADR-0165: Search performance and cost centres in the CBM
- Status: Accepted (P5-T7c). Carries out P4-Q12 and P5-Q6. Builds on ADR-0041 (the CBM as code), ADR-0057 (CBM v1),
  ADR-0067 (mapping templates), ADR-0141 (Search Console) and ADR-0163 (Tally into core). Changes ADR-0141 §4: Search
  Console has a template; and ADR-0163 §4: cost centres are mapped, no longer only kept
- Date: 2026-12-24
- Spec references: §6.3 (the domains, CBM governance), §6.6 (mapping), §8.6 (employees); Phase 5 plan D11

## Context
Two sources bring data that the CBM has no place for. Search Console's rows (clicks and impressions by search query and
page) are not sessions, so its connector has shipped without a template and a person was asked about data nobody could map.
Tally's cost centres (branches, projects, vehicles) came along with every read of a company and stayed in Bronze.

## Decision

### 1. Two entities, tenant schema 0018 (CBM 0.17)
| Entity | Domain | Kind | Fields |
|---|---|---|---|
| `search_performance_daily` | Web | fact | `date` (required), `query`, `page`, `country_code`, `device`, `clicks`, `impressions`, `ctr`, `position` |
| `cost_centre` | Finance | dimension | `code`, `name` (required), `parent_name`, `parent_cost_centre_id`, `category` |

Both are additions, so the CBM stays 1.0 and no view changes (§6.3 governance). They stand at the end of `ENTITIES`; the
migration, the views, the dictionary and the TypeScript types are generated.

- **`ctr`** is a share from 0 to 1 and **`position`** an average with 1 at the top, as the search engine works them out.
  A tool that adds days up works both out again from clicks and impressions: an average of averages is wrong. The entity's
  description says that the rows add up to less than the site's total, since rare queries are left out.
- **`query` is not personal data** in the CBM. Google leaves out queries that few people made, to protect who made them,
  and what is left is what tools need to read. The profiler still masks a value that looks personal before any prompt.
- **`parent_name`** is what the source says; **`parent_cost_centre_id`** waits for links between rows, as a ledger's
  parent does (P5-Q10; since ADR-0193 a template could write it: P5-Q18).
- A journal line's split over cost centres stays in Bronze until Phase 7 (P5-Q6).

### 2. Search Console's template, and the country's code
`google_search_console_search_performance@1` maps the connector's one stream, keyed by `rowKey`. Search Console names a
country by ISO's three letters (`ind`) and the CBM by two (`IN`). A Transform DSL expression holds at most 2,000 characters
in a Mapping Spec, too few for 249 countries, and a template that knew only some would lose the others without a word. So
the connector (1.1.0) writes `countryCode` beside `country`, from a table of its own. `zzz`, where Google does not know the
country, has no code.

### 3. Tally's cost centres, and the people who are not ones
`tally_cost_centres@1` maps the `cost centres` stream: name, the one it sits under, cost category.

**Tally's payroll keeps every employee as a cost centre**, marked `FORPAYROLL`, with their date of birth, PAN and bank
account in the same record; groups of employees are marked `ISEMPLOYEEGROUP`. Mapped as cost centres, people's names would
stand in a table every tool may read, and their PAN in its `attributes`. So:

- The parser gives them tables of their own, `employees` and `employee groups`, whether the file came over the Bridge or
  from a person. Over the Bridge they are kept in Bronze and nobody is asked (ADR-0163 §4). In a file somebody uploads they
  now look like what they are, and may be mapped to `employee`, whose names and IDs core holds as pseudonyms (ADR-0069).
- The template leaves out any row so marked that it still meets.

Without the first, a business with a payroll and no cost centres would send a table of which the template keeps nothing, and a
person would be asked about it.

## Alternatives considered
- **Search rows in `web_traffic_daily`:** its measure is sessions; a click is not one, and an impression is nobody's visit.
- **A function `country_code(x)` in the DSL:** right if a second source writes three letters. One does today, and a released
  function never changes (ADR-0044).
- **Cost centres as `department` or `location`:** a branch is a place and a project is neither. Tally does not say which a
  cost centre is; the category, which the business names itself, does.
- **The agent leaves employees out:** the Bridge passes on what Tally exports, byte for byte (ADR-0162 §1). Whether DCS should
  receive them at all is P5-Q13.

## Tests
- `packages/py/dcs_cbm/tests`: the model, the generated files, each template's shape.
- `tests/connector_templates/test_google_search_console.py`: the cassette through Bronze, the profiler, the template and the
  dry run, accepted without review; its golden rows. `connectors/google_search_console/tests`: every code of the table.
- `services/parse_worker/tests/test_tally_bundle.py`: people are never rows of `cost_centres`, and a payroll alone makes no such
  table. `tests/bridge/test_tally_core.py` (integration): a branch, a group of drivers and a driver, from the simulator to core.
- The mapping benchmark: its floors hold with the two new entities to choose from.
- The fixture tenants (`empty`, `tenant_a`) have the new views, empty.

## Consequences
- Every tenant is migrated to 0018 by the control worker (`TenantMigrateWorkflow`), as with any tenant migration.
- A Search Console source maps itself from its first sync. A template is read when a dataset is mapped: one that already
  waits for a person stays with them.
- Tally's fields follow published samples (ERP 9); TallyPrime's own export is checked with the rest (P5-Q3).
