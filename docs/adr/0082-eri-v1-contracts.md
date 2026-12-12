# ADR-0082: The Engine Runtime Interface v1 contracts: Tool Manifest, ToolRunRequest, InsightResult
- Status: Accepted (P3-T1). Builds on ADR-0070 (the DRP v1, whose paths requirements name) and ADR-0038 (the Business
  Profile)
- Date: 2026-12-12
- Spec references: §7.2 (registry and manifest), §7.3 (assessment), §7.5 (the ERI), §7.6 (results and rendering), §17.4
  to §17.6 (the three examples), §0 rule 3 (contracts are law); Phase 3 plan D1, P3-T1

## Context
The engine team builds tools against three documents and nothing else: what a tool declares about itself (the Tool
Manifest, `/dcs/manifest.json` in its image), what the runner hands it (the ToolRunRequest, `/dcs/in/request.json`)
and what it hands back (the InsightResult, `/dcs/out/*.json`). After Phase 3 they change only by a new version. §17.4
to §17.6 are examples, not schemas, and leave open: which operators a requirement may use and how a requirement path is
checked; how far the Vega-Lite a chart carries is trusted; how evidence names records; what an artifact's file may be
called; which statuses a result has.

## Decision
### 1. Three strict JSON Schemas in `contracts/`, with an example of each
`tool_manifest.v1.json`, `tool_run_request.v1.json` and `insight_result.v1.json`, `additionalProperties: false`
everywhere, as every contract here (ADR-0017). `contracts/examples/` holds one valid document of each: the SPEC's
revenue tool, its request, and a result that uses every block type (the renderer's snapshot tests and the engine team
start from it). `dcs_contracts` ships byte-identical copies and checks documents against them; errors name the JSON
path and the rule, never a value. A failing `oneOf` is reported inside the branch the document meant (the block whose
`type` it names, or the object branch whose keys it has), so a broken chart says `…/spec/data: additionalProperties`,
not `oneOf`.

### 2. The manifest: requirements over DRP paths, checked beyond the schema
- **Conditions** are `{path, op, value}` tests combined with `all`, `any` and `not` (§17.4 shows `all` only; `any`
  lets a tool say "invoices or payments", P3-Q2), at most six deep. Operators: `eq`, `ne`, `gt`, `gte`, `lt`, `lte`,
  `in`, `contains_any`, `contains_all`, `exists`. A missing path, or an absent entity, fails every test but
  `exists: false` (the evaluator, P3-T5a).
- **Every requirement path is a DRP path**: `dcs_contracts.drp.drp_path_types` walks the DRP v1 schema and says which
  JSON types a path holds; a path no DRP has is refused, and so is an operator that does not suit the path (`gte` on a
  readiness string) or a value that does not suit the operator. Relevance factors may also read `profile.<field>` of
  the Business Profile (industry, goals, channels…), which requirements may not: eligibility is about data only.
  `unlock_hints` keys are DRP paths too. The registry passes the CBM's entity and view names, so `entities.invoic…`
  and `engine_api_v1.invoce` are refused even though the DRP schema allows any entity-shaped key.
- **`params_schema` is a JSON Schema for an object**, with local `$ref`s only (no schema is fetched); T-04 draws the
  parameters form from it and the runner checks a run's params against it (`params_errors`).
- `kind` is a closed list (`analysis`, `forecast`, `monitor`, `action`, `utility`), `compute` values are Kubernetes
  quantities with bounds (the runner caps them by the panel), `schedule_default` is five numeric cron fields or null,
  `core_for_industries` names Business Profile industry codes, a group (`retail.*`) or `*`.

### 3. The request carries no secret
`db.dsn_env` is the constant `DCS_DB_DSN` and `db.schema` the constant `engine_api_v1`: the request names where the
login is, never the login. `deadline` is UTC (`…Z`). `trigger.type` adds `contract_test` to §17.5's three, for the
registry's import test. `drp_snapshot_version` may be null: a tenant can run `ref.echo` before its first load.

### 4. The result: a closed set of blocks, and charts as a closed subset of Vega-Lite
- Blocks are exactly §7.6's types: `kpi`, `kpi_group`, `timeseries`, `table`, `chart` (§7.6's bar, line, area and
  scatter), `segment_list`, `forecast`, `anomaly_list`, `recommendation`, `narrative`, `action_proposal` (a reference
  to one of the result's proposals). Units are minor units of a currency (`INR_minor`) or a count, share or duration.
- **A chart's spec is an allowlisted Vega-Lite 5 unit spec in the schema itself**: inline `data.values` only (no
  `url`, `datasets`), marks without `image` or `geoshape`, no `transform`, `params`, `layer`, conditions or
  `*Expr`; format strings from a fixed character set. Vega's loader is what fetches URLs and its expressions are what
  run code, so a spec that passes cannot do either. The renderer (P3-T8) adds a loader that refuses every request.
- **Evidence names records by ID or by a filter** of `{field, op, value}` on CBM fields, which D-07 binds as values,
  instead of §17.6's `ids_query` string: a query string would have to be parsed or run as SQL.
- **Artifacts** are flat file names under `/dcs/out/artifacts/` (no `/`, no `..`).
- Statuses: `ok`, `partial`, `insufficient_data` (exit code 10, "needs more data"); `message` says what is missing.
- `result_errors` also checks what a schema cannot: unique IDs; proposals that exist; table rows within their columns
  and record columns with an entity; chart channels that name fields of the data; forecasts within their interval; and,
  from the runner, the run's own `run_id` and `tool_id` and the manifest's declared `outputs`.

### 5. Python shapes as TypedDicts; TypeScript types with the renderer
`dcs_contracts` has no Pydantic dependency and every contract module gives `TypedDict` shapes to producers (ADR-0017);
these three do the same, instead of the Pydantic models plan D1 named. The TypeScript types come with their first
reader, the renderer (P3-T8a), next to the components that use them.

## Consequences
- The engine team can validate a manifest by hand (`python -m dcs_contracts.tool_manifest manifest.json`); the
  `dcs-tool` CLI (P3-T3b) and the registry (P3-T2) run the same functions.
- A DRP v2 that renames a path breaks manifests that name it: requirements are only as stable as the DRP, which is a
  contract too (ADR-0070).
- Vega-Lite features outside the subset (layers, transforms, selections) need InsightResult v2; tools compute their
  data instead.

## Alternatives considered
- **Accept any Vega-Lite spec and sanitise at render time**: the spec grammar is large and grows; a closed schema is
  checkable on the server, before storage.
- **Pydantic models generated from the schemas**: a second source of truth for the same rules, and a new dependency for
  a package every service imports.
- **Requirements as free expressions** (`invoice.months >= 1`): would need a parser and a sandbox; JSON tests are
  checkable against the DRP schema as data.
