# CLAUDE.md — DCS-PIS Exoskeleton
Source of truth: docs/SPEC.md (this build specification). Current phase: see docs/PROGRESS.md.

## Rules
- Work ONLY on the current phase scope. Out-of-scope ideas → docs/ENGINE_BACKLOG.md or OPEN_QUESTIONS.md.
- Contracts in /contracts are versioned. Changing one requires an ADR + version bump.
- LLM output = specs only. Never execute LLM output as code. Never compute business figures with an LLM.
- Every data-access path must go through TenantContext. Add isolation tests for new routes.
- Never log secrets or raw PII. Never commit .env files.
- MFA is always enforced (all environments). Operator-owned values are panel settings (ADR-0011).
- Tests are mandatory (unit + integration minimum). Run `make test` before every commit.

## Commands
make dev | make reset | make seed | make test | make test-go | make test-e2e | make lint | make codegen | make gate PHASE=N

## Style
Python: ruff + mypy strict, async SQLAlchemy, Pydantic v2. TS: strict, server components by default, shadcn/ui.
Go: golangci-lint (`.golangci.yml`), standard library first; no module may start a program (`os/exec` is denied),
but for `bridge_agent/internal/update/start.go`, which starts only an agent DCS signed (ADR-0169) or the program it
carries for ODBC drivers (ADR-0179, ADR-0189).
Commit format: conventional commits.

## Repo map (Phase 0 + 0.5)
- `packages/py/dcs_common` — settings, JSON logging with redaction, problem+json, ids, OIDC auth, audit hash chain, telemetry, tenant context
- `packages/py/dcs_authz` — RBAC policy engine; roles × permissions live in `policies.yaml`
- `packages/py/dcs_vault` — envelope encryption (AES-256-GCM) + KeyService (local dev / AWS KMS)
- `packages/py/dcs_cbm` — the CBM as code (`entities/`, one module per §6.3 domain; ADR-0041, ADR-0057) and tenant
  DB migrations. Core tables, quarantine tables, `engine_api_v1` views, the field dictionary and `@dcs/cbm` types are
  generated: change an entity, then `uv run python -m dcs_cbm.codegen --migration <slug>` and add the revision to
  `SCHEMA_VERSIONS` in `migrate.py`. `templates/`: mapping templates (ADR-0067), known exports as roles named by
  their headers and the fields they fill; a released template never changes (a new mapping is a new version), and
  `test_templates.py` checks each fits the CBM. `Template.when` (ADR-0163): a child a record makes by what it is; `kept`:
  Tally's streams that stay in Bronze unasked (the mapping step answers `KEPT`); Tally keeps its payroll's people as
  cost centres, and `formats/tally.kind_of` gives them tables of their own (ADR-0165)
- `packages/py/dcs_dsl` — Transform DSL (ADR-0043, ADR-0064): Lark grammar, type checker, compiler to DuckDB and Postgres
  SQL with `dsl_*` helpers (`install()`); every function needs cases in `examples.py`, which both engines run, and a
  place in `test_properties.py`'s generator. Patterns go through `regex.py`'s subset, which both engines read alike.
  Tenant DBs get the helpers from a tenant migration, and a released helper never changes its body: a new body gets a
  new name (ADR-0044). `references.py` (ADR-0193): `ref(entity)` and `ref_of(entity, "stream", key)`, a field's whole
  expression and no functions; `key_shape` says whether two keys write the same text
- `packages/py/dcs_transform` — compiles an accepted Mapping Spec (one DuckDB query per entity) and loads Bronze
  parts into `core` and `core_quarantine` (ADR-0046); core IDs are UUIDv8 over the source record's identity, pinned
  by a golden test (ADR-0045). Dimensions keep SCD-2 versions; facts are one row per record, updated in place, and
  amounts in the org's base currency get their base amount (ADR-0058). `dry_run` runs the same queries over a
  dataset's first rows without writing and checks four assertions (ADR-0062); only its `summary()`, which holds no
  values, may leave the process. Mapping Spec v2 (ADR-0065) adds `unpivot` (wide columns become rows first) and
  `lookups`: other committed datasets, pinned by ID, made into DuckDB tables by `CompiledSpec.stage_lookups` before
  the entity queries; each lookup's value is computed once per row (`dcs_dsl.with_lookups`), never inside a helper.
  v3 (ADR-0193) adds `ref_of`: the core ID another stream of the same source gives a row, computed and never looked up;
  `links.py` says whether that stream's live mapping still makes it (`ParentSpec`), and a load leaves a reference that
  no longer holds empty (`broken_links` in the audit).
  `tps` keeps the tenant's Tenant Pipeline Spec versions (`mapping.tps_version`: a semver and a hash of what
  the live specs compute; a new version whenever they change, in the same transaction; `restore` writes
  forward), and `replay` rebuilds core from Bronze with one, in one transaction: a rewind, then the ordinary
  loads (ADR-0068). `protect` (ADR-0069): a secret field fills `_enc` (AES-GCM with a keyed nonce, so the
  same value writes the same bytes), `_hmac` and `_hint`; an employee's personal fields, attributes and
  source key become pseudonyms whose values go to `core.pii_vault` (insert-only for workers), and its IDs
  are keyed. `drp` (ADR-0070) builds the Data Readiness Profile from core and keeps it in `drp.snapshot`
  when it changes. `carry` (ADR-0120): an API stream's later dataset copies its stream's live version
  (`mapping_spec.carried_from`, never `carried:` in the provenance) when it has the columns `needs` names; a copy
  compiles `sparse` (a missing optional column is null), `tps.live` leaves copies out, and `follow` moves them when
  their root is replaced (a person's acceptance, a restore); so do a database's tables and the Bridge's named ones
  (`STREAMED`). No Temporal, S3 or settings code here: the transform worker brings those (and each lookup's
  Bronze, and the tenant's `Keys`)
- LLM boundary (ADR-0044, plan D4): `lint-imports` (in `make lint`) forbids the Model Gateway and LLM SDKs on the
  transform and data path; a package added to that path goes into the contract in `pyproject.toml`.
  `tests/security/test_mapping_model.py` (ADR-0079): no personal value of the corpus reaches a prompt, log or meter
  row; cells with instructions, hostile answers and non-DSL expressions change nothing beyond a draft
- `packages/py/dcs_tool_sdk` — the Tool SDK (§7.8, ADR-0083), the engine team's whole interface: a tool module marks
  its handler `@run`, and its image (`FROM` the base in `infra/docker/tool.Dockerfile`) runs `python -m dcs_tool_sdk
  <module>`. `ctx.db` reads `engine_api_v1` only; `ctx.emit` checks the InsightResult and writes `/dcs/out/result.json`;
  exit codes 0 / 10 (`InsufficientData`) / 20 (params) / 1. stdout carries protocol lines only (`print` goes to
  stderr) and failures are logged by type and place, never message. `testing.Sandbox` runs a handler in a temporary
  sandbox layout. It imports nothing first-party but `dcs_contracts` (import-linter), where the ERI's paths, exit
  codes and stdout-line parser live (`tool_run_request`). `dcs-tool` (`cli.py`, ADR-0109): `validate`, `run`,
  `contract-test`, each run `python -m dcs_tool_sdk <module>` in a new process, stopped at the timeout; a tool that
  reads views gets a scratch database on the developer's Postgres (`fixture_db.py`, `--pg`/`DCS_TOOL_PG`). The suite
  (`dcs_contracts.contract_test`) and the fixture tenants (Tool Fixture v1, `dcs_contracts/fixtures/`, checked and
  rebuilt by `tests/tool_fixtures` with `DCS_UPDATE_GOLDEN=1`) are in the contracts, so the registry runs the same
  suite (P3-T2b). `empty` comes from the CBM lock; `tenant_a` is Northwind Fitness through parsing, the corpus
  acceptance's accepted specs (`test_acceptance.accept`) and the loader, an integration test (ADR-0109 §5): rebuild
  it after a change to the CBM, the corpus, the mapping step or the loader
- `packages/py/dcs_connector_sdk` — the Connector SDK (§5.4, ADR-0116): a connector subclasses `RestConnector`
  (`spec.json` beside its module, checked by `dcs_contracts.connector_spec`; a `RestStream` per stream, a search
  API's with `method="POST"`, a `body` and `max_pages`, ADR-0124; `auth`, `CHECK`) and `read` yields `RecordBatch` / `StateCheckpoint` / `LogEvent`. dlt's `RESTClient`, paginators and
  session only: the cursor state is DCS's (`state.CursorTracker`: from the cursor inclusive, hashed boundary
  keys), dlt's telemetry is off and its logger kept at WARNING (it logs headers at DEBUG). `ratelimit.py` (ADR-0126):
  the session's `send` is a `Retrier` (dlt's rules: 429, 5xx, `Retry-After`; full jitter), a token per attempt from a
  `Limiter` (`limit(session, limiter)`): the bucket is `step`, pure, and `BUCKET_SCRIPT` its Lua twin for Redis (keep
  the two equal; the acquire worker runs it); a 429 holds the quota for every worker. Errors are `CheckReason`
  codes, never the vendor's words (`reason_for` maps an answer a vendor gives instead of 401). Tests replay
  cassettes (`cassette.py`, our own JSON; synthetic ones name their `reference`; `scrub_errors` refuses real
  credentials; a request's `json` body matched as canonical JSON) on the production session via
  `testing.replay_session`. `contract_test.run` (ADR-0149) is the contract suite every connector's tests call once with
  their config (`tests/connector_contract` checks they do); `live.py` is the nightly live job's runner
  (`connectors-live.yml`, `DCS_LIVE_<CONNECTOR>` secrets, counts only). Its security cases (ADR-0150): hostile
  addresses, no credential logged, forged webhooks; an address the owner types goes through `addresses.typed_address`.
  `tests/security/test_api_responses.py`: no response schema holds a secret but those allowed for a reason.
  Writers (ADR-0116 §7), local files the acquire worker uploads: `landing.py` (pages as received, `.jsonl.zst`),
  `bronze.py` (ADR-0022's flattening into the parse worker's Bronze layout; `tests/connector_bronze` keeps it equal
  to the NDJSON parser's: change both), `manifest.py` (`api_manifest`). A table's dataset is named after it,
  never numbered (`payments`, `invoices-line_items`; ADR-0119 §4): core IDs are made from it. Pages parse with
  `Decimal`: numbers as written. `oauth.py` + `oauth_providers/<provider>.yaml` (ADR-0122): the OAuth providers
  (sign-in and token addresses, PKCE, refresh semantics, scopes per connector and stream), read by control-api and
  the acquire worker alike, and Authlib's sign-in address, PKCE and `TokenSet`; each provider's app is a pair of
  panel settings generated from the files (`config/catalog.oauth_apps`). `simulator.py` (ADR-0122 §8): the vendor
  simulator, standard library only (compose's `vendor-sim`, port 8090): every provider's sign-in page (Allow/Deny),
  token and revoke endpoints with the simulator's own app, and `connectors/*/cassettes` served under
  `/api/<connector>`; control-api and the worker point at it when `vendor_simulator_url` is set (refused in staging
  and prod; its host in `acquire_private_hosts`). `webhooks.py` (ADR-0127): the spec's signature schemes, `verify`
  in constant time and `sign` for tests; a connector with `webhooks` reads an event's records (`webhook_records`) and
  the vendor's own time for it (`webhook_time`). `sql/` (ADR-0152): a database connector subclasses
  `DatabaseConnector` (Connector Spec v2's `database` block; the engine's package brings its driver, `dbapi_connect`
  to the `Target` the worker's `reach` gives, and `begin`, its read-only transaction); every session is rolled back,
  every statement a `SELECT` built from reflected identifiers (`statements`, a property test over every dialect);
  `discovery` finds tables, keys, foreign keys and cursor candidates; `naming.stream_name` is pinned (a table's
  stream names its dataset); tables are read in keyset snapshots resumable across syncs, then cursor increments with
  a lookback and a whole re-read every `Limits.reread` (state version 2: `mode`, `position`, `high_water`,
  `whole_at`, and the `key` and `cursor_field` its values are of), pages end at their size in bytes too (ADR-0190:
  `held_rows`, how many rows a driver is asked for at a time; `abandon`, an answer read no further); `values.encode`
  writes every value as text, a whole number, a boolean or null; `catalog` is a discovery as (compressed) bytes. `Tls`
  (ADR-0166): the public CAs, the owner's `ca_file`, its name checked or not, or a pin; `server_certificate` looks at a
  server's after the engine's `before_tls`, and `PINS_ANY` says whether its driver can pin one a CA signed. An engine
  may read its own catalog (`catalogue`, `reflect`) and say what a key is ordered by (`ordered`);
  `discovery.identifies`: which unique index may serve as a key (never a partial one or one over an expression)
  (ADR-0171). `sql/links.py` (ADR-0193): the foreign keys between the owner's tables that a manifest (v2) names, only
  where both sides write a value alike (`written_as`: a new engine's type names go there). `sql/dictionary.py` (ADR-0185) is such a catalog for every engine that reads its own: `Asked` puts the
  rows of its queries together (`index_name`, `place` ...), and `Declared` is a column's type in the server's words,
  with how it is asked for and bound. `SELECTS_ONLY`: the session refuses to send anything but a `SELECT` (the engine's
  own words in `own_statements`), where a read-only transaction is not enough; `release` and `between_pages`: a
  transaction a page, over before its rows are worked on (ADR-0192: the suite's case `alter`); `upper_bound`: what is
  asked before a page of changes, for a cursor others may have passed; `dictionary.Spaces`: a catalog per schema.
  `sql.base.TableConnector` is what every engine shares (`DatabaseConnector` is it over SQLAlchemy), `reading` its
  words, `tls` its context: an engine without SQL is a `TableConnector`
  (ADR-0172). `sql/odbc.py`'s `Odbc` (ADR-0180) connects nowhere: the spec of what an ODBC driver on a client's computer
  reads, without `auth` (`connector_spec.on_the_machine`: never a source DCS signs in to). `nested.keyed` gives each
  item of a row's lists `_key` and `_parent_key`, the same in every read; `database_manifest` names `_key` as such a
  table's key. `warehouse.Warehouse` (ADR-0173) is a `TableConnector` over the vendor's HTTPS API: it is given a guarded
  `requests` session as an API's connector is, `render` writes a statement of `statements` in its dialect, `signed`
  signs a JWT (`fingerprint`: its key's name), `documented` makes an answer that is not as documented the vendor's
  fault; `OpenTable.enforced` (does the engine hold rows to the key) and `.mark` (unchanged since: not asked for). Its
  tests run on SQLite (`sql/testing.py`'s `Lite`). `sql/contract_test.py` (ADR-0153) is the database contract suite,
  which each engine's integration tests call once with a `Fixture` on the real engine. import-linter: the contracts,
  dlt, requests, jsonschema, pyarrow, Authlib and PyYAML only, and SQLAlchemy in `sql/` alone
- `connectors/<id>` — a connector per package (ADR-0119): its `RestConnector`, `spec.json`, synthetic `cassettes/`
  (one per stream and the check) and tests; the entry point `dcs.connectors` ships it to the acquire worker, and
  the root `pyproject.toml` (workspace, import-linter's connector contract), the Makefile, CI, `gate.sh` and the
  Dockerfile name each one. Its streams' templates live in `dcs_cbm/templates/<id>.py`, bound to the parser family
  `<id>`; `tests/connector_templates` maps its cassettes through Bronze, the profiler, the template and the dry run
  against golden core rows (`golden.py`, shared; `DCS_UPDATE_GOLDEN=1`); `test_postgres.py` and `test_mongodb.py` there
  take a real database from S-04's routes to core (`owner_database.py`: every worker, for the next engine too;
  `shop_database.py`: Postgres's shop, which `tests/bridge/test_database_core.py` reads through the Bridge as well). A
  connector with webhooks keeps its events in `webhooks/events.json` (synthetic until recorded). `razorpay` is the first (webhooks too); `hubspot` the OAuth
  reference (ADR-0124: the CRM search by last change, oldest first, 50 pages a sync; owners and pipelines read whole);
  `salesforce`, `zoho_crm` and `pipedrive` (ADR-0130) answer each account at its own address: the provider `keep`s
  the token answer's field (`instance_url`, `api_domain`), the connector names it in `BASE_FROM`, and `base_for` and
  the egress guard use it (Pipedrive's API token: the `company_domain` setting); Zoho is `regional` (the callback's
  `accounts-server`: the code is exchanged and every refresh sent there); Salesforce reads tasks and events by the
  Bulk API 2.0 (a query job, polled, its CSV result sets); `freshsales` and `leadsquared` (ADR-0131): an address the
  owner types or picks (`base_for`), Freshsales' list view found first (`stream_for`) and read whole, LeadSquared's
  leads made objects from attribute pairs (`transform`); `quickbooks_online` and `xero` (ADR-0133): QuickBooks'
  company kept from the sign-in's callback (`realmId`, a provider `keep` with `from: callback`) and its paging
  written into the query (`QueryPages`), Xero's organisation found by `GET /Connections` (`stream_for`) and its
  Microsoft JSON dates written as instants (`iso_dates`); `zoho_books` and `odoo` (ADR-0134): Zoho Books' one
  organisation found by `GET /organizations`, Odoo's JSON-RPC at the address the owner types (a spec `hosts`
  setting), its `[id, name]` links made objects (`odoo_record`). `stripe` and `paypal` (ADR-0135): Stripe's lists
  by creation time (`StripePages`, a pinned `Stripe-Version`), PayPal's client-credentials token kept in memory and
  Transaction Search walked in 31-day windows (`TransactionWindows`). `shopify` and `woocommerce` (ADR-0136):
  Shopify's provider an `account_host` (the source's `shop` setting is where it signs in; the callback's `shop` must
  match; `token_params` `expiring=1`), its GraphQL throttling a 200 read as a 429 (`answer_status`); WooCommerce at
  the store's typed address; their cassettes and Odoo's are recordings (`cassette.Recorder`, from instances on the
  build server). `amazon_seller` (ADR-0137): the `amazon` provider's page takes DCS's app ID (`app_id_param`, a
  third panel value) and the seller is kept from the callback; `vendor_approval` keeps a provider's sources waiting
  (`awaiting_approval` on S-03's connector, `oauth-awaiting-approval` on a start) until its app is set up.
  `google_ads` (ADR-0138): `RestStream.lookback` reads restated days again (the cursor never moves back); the
  `google` provider serves Ads, Analytics and Search Console; a row's identity is one value (`rowKey`) when the
  vendor's is several fields. `meta_ads` (ADR-0139): the `meta` provider's `exchange_grant` trades the code's
  short-lived token for a long-lived one (no refresh tokens); Meta's 400s are read by code (`answer_status`).
  `linkedin_ads` (ADR-0140): `vendor_approval`; `AnalyticsWindows` writes Rest.li's query into each address itself
  (structure unencoded, URNs encoded), 30 days a request. `google_analytics_4` and `google_search_console`
  (ADR-0141): aggregated reports, said so in their streams; GA4 reads its property's currency from the Admin API
  (`HOSTS`); Search Console's connector adds each row's two-letter country (`countries`, ADR-0165). `mailchimp` and `klaviyo`
  (ADR-0142): Mailchimp's API key names its data centre (`base_for`); Klaviyo's JSON:API attributes are flattened
  beside each `id`. `freshdesk` and `zendesk` (ADR-0143): the helpdesk's address from a setting; Zendesk's
  incremental export by `ExportPages` (`start_time` first, then `cursor`). `google_drive`, `onedrive` and `dropbox`
  (ADR-0147): `DriveConnector`s (`dcs_connector_sdk.drive`, `stat` and `download`), whose picks control-api keeps beside
  the settings (`PUT /v1/sources/{id}/files`); the acquire worker's `drives.py` fetches each changed pick into staging,
  `sources.drive_files` on the control worker makes it an upload and the sync starts its `IngestFileWorkflow`; a
  connector's `HOSTS` may name `*.<domain>`. Picking (ADR-0148): Google Picker for Google Drive (the browser's own
  token, `lib/google-picker.ts`); OneDrive and Dropbox `browse` through `BrowseDriveWorkflow`, the listing sealed with
  the tenant's key and opened by control-api (`drive_picker.py`); only S-08 gets Google's picker hosts
  (`DRIVE_PICKER_PAGE` in `lib/security-headers.ts`). The Makefile, CI and `gate.sh` (which loops over
  `connectors/*`) run each connector's tests at a 95% floor. Databases (entry points `dcs.database_connectors`):
  `postgres` (ADR-0153): psycopg to the checked address, `verify-full` against the owner's CA or certifi (`verify-ca`
  for a pin or a CA of that server alone, ADR-0166), every
  session `READ ONLY` with `SET LOCAL` timeouts, reasons from SQLSTATEs, awkward types as the server's text; its
  database tests are `-m integration`. `mysql` (ADR-0171) is MariaDB's class too (`mariadb`: its own spec, and what only
  it has asked of the server): PyMySQL over a socket of ours, `catalog.py` reads `information_schema` (never `SHOW CREATE
  TABLE`), dates of zeros are null and counted, other impossible ones the server's text; `tests/mysql_servers.py` starts
  the real servers and holds the cases both engines run. `mongodb` (ADR-0172): PyMongo to one member, a filter made only
  of names and values read from it; `documents.py` makes a document a row and says "later in MongoDB's order" across
  types (`after`); a source without a port asks its service record (`SERVICE`, `egress.database_reach`);
  `tests/mongo_wire.py` is a stand-in server, and the profiler says what DCS did (`Fixture.wrote`). `bigquery`
  (ADR-0173): a table is read as it lies (`tabledata.list`, free), its changes by a query that says the most it may be
  billed (`Limits.max_scan_bytes`, `cost_limit`); tables sharded by day are one stream (`Days`); `tests/bigquery_api.py`
  is Google's stand-in, on SQLite. `snowflake` (ADR-0174): its SQL API; one statement a table (no order where a sync
  reads it whole: sorting is billed), cancelled when nobody waits for it; date-times asked for in one fixed form
  (`values.Typed`); its names are in capitals, so its streams end in a hash; `tests/snowflake_api.py`. `oracle`
  (ADR-0185): python-oracledb's thin mode, one schema a source; `wire.py` stands where the driver looks for `socket`, so it
  opens one connection to the checked address and follows no redirect (`redirected`); dates are asked for as text
  (`TO_CHAR`: nanoseconds, years BC); a value above the cap is left out by the server (`values.LeftOut`); a transaction a
  page (ORA-01555); `tests/oracle_server.py` starts the real server (`DCS_TEST_ORACLE=host:port:password` uses one that
  runs). `mssql` (ADR-0186): pyodbc over Microsoft's driver (`scripts/install_msodbcsql.sh`; in the Dockerfile's target
  `acquire` alone), which is told the server is a `Gate` on 127.0.0.1 (`gate.py`): that goes to the checked address, makes
  TLS and follows no redirect; a value goes back in its
  column's type and collation; `rowversion` is read below `MIN_ACTIVE_ROWVERSION()`, asked first; `tests/tds_server.py` is
  a stand-in server, and a real one (`mssql_server.py`, `DCS_TEST_MSSQL=host:port:password`) runs on x86 only: CI
- `catalog/` — the connector catalog (§5.3, ADR-0128): `seed/<id>.yaml` per system, checked against `schema.json`
  (catalog entry v1; internal data, not a contract) and against each other (the ID is the file's name; no name for
  two systems), shipped in the image (`DCS_CATALOG_DIR`) and loaded by bootstrap at every deploy. The seeds are the
  truth for research data: never `FULL` without `verified_source` and `verified_at`; an entry without them is a
  hypothesis. `docs/research/connector_coverage.md` is written from them (`scripts/catalog_coverage.py`, `make
  codegen`; a test fails when it differs)
- `catalog/` — the connector catalog (§5.3, ADR-0128): `seed/<id>.yaml` per system, checked against `schema.json`
  (catalog entry v1; internal data, not a contract) and against each other (the ID is the file's name; no name for
  two systems), shipped in the image (`DCS_CATALOG_DIR`) and loaded by bootstrap at every deploy. The seeds are the
  truth for research data: never `FULL` without `verified_source` and `verified_at`; an entry without them is a
  hypothesis. `docs/research/connector_coverage.md` is written from them (`scripts/catalog_coverage.py`, `make
  codegen`; a test fails when it differs)
- `engine/reference_tools` — the reference tools (§7.7, ADR-0084), deliberately trivial: `ref_tools.<name>` holds a
  tool's `@run` handler and `ref_tools/manifests/ref.<name>.json` its manifest, checked against the CBM by
  `test_manifests.py`. One `Dockerfile` builds an image per tool (`--build-arg TOOL=<name>`); `smoke.sh` runs one as
  the sandbox will. A dev dependency only: never in the services' image. Real analytics never go here
  (docs/ENGINE_BACKLOG.md)
- `engine/README.md` — the engine team's guide (P3-T10): write, test, build, sign and hand over a tool with the Tool
  SDK and the contracts alone. `engine/gate_tool` (`acme.membership_plans`) is the tool built only from it: its files
  are the guide's code blocks byte for byte (`engine/reference_tools/tests/test_guide.py`; change one, change both),
  and `test_runs_docker.py` imports, tests, publishes, assesses, activates and runs it
- `packages/py/dcs_model_gateway` — the Model Gateway (ADR-0048), used only by the mapping worker (import-linter D3):
  Bedrock Converse (in-region only), OpenAI-compatible (the regions the deployment names, https only) and fake
  providers, `prompts/<task>@vN.yaml` (a released prompt never changes: new wording, new version), answers checked
  against the prompt's schema with one repair turn, every call metered. Cell values enter a prompt only as
  `Ask.samples`, masked by `masking.py` with the tenant's derived key; every rendered prompt is scanned for personal
  data first (ADR-0055). Response cache per organisation and a monthly budget (ADR-0056): a spent budget raises
  `BudgetSpentError`, and the mapping worker then sends the version to review.
  Its Control DB side (policy, meter, route, cache `llm_response`, budget) is `control_api/llm.py`, which never
  imports the gateway
- `services/control_api` — FastAPI control plane + Control DB migrations + provisioning workflows (`control` task queue)
  - `profiling.py` + `semantics.py` — dataset profiles in a locked DuckDB (ADR-0021, ADR-0052, ADR-0053): types,
    statistics, semantic types and the PII class that masking reads, keys, time. Detectors are SQL over `{v}` with a
    test case each in `test_semantics.py`. A party's column (*Customer*, *Payee* ...) and notes are personal
    (ADR-0079); the mapping worker reads stored profiles through `semantics.from_header`, so a new header rule
    applies to old profiles too. `inclusion.py` (ADR-0054): column samples and key filters, links between
    a tenant's datasets
  - `config/` — control panel (ADR-0011): settings catalog + `ConfigRegistry` (panel > env > default, sealed
    secrets, history, audit). **Every new operator-owned value goes into `config/catalog.py`**, not env/constants.
    Type `networks` (ADR-0166): public addresses or small ranges; `wheels.egress_addresses_<region>` are those S-04 asks
    owners to let in
  - `world.py` + `regions.py` — four-region world map and sign-up country rules (ADR-0012)
  - `mappings.py` — a person's mapping decision (ADR-0063; `relinked` when it reaches other tables, ADR-0193) and edit
    (ADR-0072; tests seed a database's linked tables with `testing.seed_tables`): the API never opens a tenant DB,
    so it runs `MappingDecisionWorkflow` or `MappingEditWorkflow` on queue `mapping` and waits
    (`WorkflowStarter.execute`; tests give `InlineWorkflows.handlers` the answer); the Workbench's live dry run is
    `MappingTrialWorkflow` on queue `dry-run` (ADR-0073)
  - `routers/model_gateway.py` — M-11's `GET /v1/admin/llm`: the gateway's settings, routes and metered usage for
    staff, figures counted by Postgres (ADR-0076)
  - `routers/model_admin.py` — M-07's `GET /v1/admin/model`: the CBM, schema revisions, templates this release
    carries, tenants by CBM version, and Mapping Memory as counts only, never headers (ADR-0077)
  - `concierge.py` + `routers/concierge_admin.py` — concierge cases (ADR-0078): a person asks the DCS team about a
    dataset (`POST /v1/mappings/{id}/help`, a reason from a fixed list; `MappingHelpWorkflow` checks the dataset and
    returns counts and CBM names only), and M-08's staff queue; every change audited in the tenant's chain
  - `pipeline.py` — `POST /v1/tps/replay` starts `ReplayWorkflow` (a replay, or a restore and a replay) for the
    caller's tenant and answers 202 without waiting; the request is audited (ADR-0074)
  - `memory.py` — Mapping Memory's table `mapping_memory` (pgvector, migration 0011; `bootstrap` creates the extension
    as the admin): the mapping worker writes an organisation's accepted fields, metadata only, and recalls the closest:
    its own, and other organisations' only through `mapping_memory_shared` (migration 0012: fields and counts, never
    headers or organisations, at least two organisations) (ADR-0063 §5)
  - `tool_registry.py` + `oci.py` — the tool registry (ADR-0085, migration 0013): staff import a version by
    repository and digest, never a tag (`/v1/admin/registry/tools`, M-09). `oci.read_image` reads
    `/dcs/manifest.json` from the image's layers over the Distribution API (every blob hashed, sizes capped, nothing
    runs); the manifest must keep to the contract, the CBM and ERI 1.0, and a version never changes. Tests build
    images in memory with `oci_testing`; `make tools` pushes the reference tools to compose's `registry`.
    `cosign.py` (ADR-0110): an import first needs a cosign signature by the panel's `electricals.tool_signing_key`
    (a guarded setting: staff admins only; none set, nothing imported); `cosign_testing` signs as `cosign sign --key`
    does (`FakeRegistry` signs with `TEST_KEY` unless `unsigned`; `push_tools.sh` with the dev pair `make env`
    makes). Staff retire a version or a whole tool for good, audited; then every assessment and schedule is asked.
    Each new version starts `ContractTestWorkflow` (ADR-0111): the runner runs `dcs_contracts.contract_test`'s
    cases in the sandbox against the fixture tenants, which `contract_tests.ensure` builds once as `t_fx<hash>`
    databases on the tenants' cluster; `contract.record` keeps the report and rejects a failing `imported` version.
    Staff publish a version whose test passed (ADR-0112); only `published` versions are offered, pinned, scheduled
    and run, so tests that need one call `testing.publish` (a passing report, then the route)
  - `assessment/` — §7.3 by rules alone (ADR-0091; import-linter D7: no model, no I/O): `conditions` evaluates
    requirements and factors over the DRP and `profile.<field>` (missing or null fails every test but `exists: false`)
    and says what a failing one lacks as needs; `scoring` has the `AssignmentScorer` Protocol, `RuleScorer`, statuses
    and the plan's top K; `explain` templates the words from the manifest, the profile's titles and the DRP's counts.
    `test_assignment_table.py` runs whole (profile, DRP) fixtures over the reference catalog at the panel's defaults:
    a changed manifest, default or rule shows there as a changed set
  - `toolkit.py` + `routers/toolkit.py` — the assessment's I/O (ADR-0092): `AssessmentWorkflow`, one per tenant
    (`wf:assessment:<tenant>:toolkit`, queue `control`: only the control worker reads the tenant's DRP); anything
    that wants one calls `toolkit.request(workflows, org, tenant, reason)`, a signal-with-start. Versions in
    `toolkit_recommendation` (migration 0015, append-only), a new one only when the content hash changes; a gap keeps
    numbers and booleans only. `POST /v1/assessments`, `GET /v1/toolkit/recommendation` (latest, with `changes`).
    A change to what an assessment reads asks for one (ADR-0092 §6): routes call `toolkit.ask` after they commit
    (it logs instead of failing); workers run `assessment.request` on queue `control`; a change for everyone signals
    `AssessAllWorkflow`
  - `marketplace.py` — T-02/T-03's `GET /v1/registry/tools[/{id}]` (ADR-0096): each active tool at the version the
    assessment reads (`toolkit.assessable_tools`), the same for every organisation; `q`, `category` in whole
    segments, the top-level requirements in words (`explain.requirement_words`, from the manifest alone). Each
    recommendation item keeps `requirements: [{index, held}]` (booleans only) for T-03's ✓/✗
  - `activation.py` — the toolkit (ADR-0093, migration 0016 `tool_activation`): `POST /v1/toolkit/activate` follows
    the latest recommendation (primary → `PRIMARY` within `engine_bay.primary_tool_cap`, secondary → `ADDON` while
    `engine_bay.addons_free`; locked and not relevant refused), pins the minor it assessed (runs take its newest
    release; a new minor or major needs activating again), audited as `tool.activated`, rows never deleted;
    `GET /v1/toolkit/activations` (each with its running version's `params_schema` and `schedule_default`);
    `PATCH /v1/toolkit/activations/{tool_id}` pauses or resumes (ADR-0098, audited) and sets the schedule.
    `schedules.py` (ADR-0103): a Temporal Schedule per activation (`tool-run:<tenant>:<tool>`; the release's
    default cron, the org's own at most hourly, or off; the profile's time zone; paused with the tool), kept in step
    by `ToolSchedulesWorkflow` (signal-with-start per tenant or for all; routes `schedules.ask` after they commit,
    the control worker at start); tests use `testing.FakeSchedules`. `entitlements.py` (ADR-0094):
    `can_run(ctx, tool, version)` allows, or denies `not_activated` / `paused` / `outside_pin`, cached in Redis
    under the tenant's prefix and the org's generation (`forget` after an activation commits; a cache out of reach
    is skipped), then `minutes_spent`, read fresh every time; the runs route answers 409 `not-entitled` and the
    runner checks again in `tools.prepare`. Tests seed toolkits with `testing.seed_activation`. `quota.py`
    (ADR-0104): panel `engine_bay.sandbox_minutes_month` per org and UTC month over `sandbox_usage`; when a run's
    attempts end, `ToolRunWorkflow` asks the control worker (`toolkit.sandbox_minutes`), which tells the roles
    holding `tools:manage` at 80% and 100%, once each a month (`sandbox_alert`, migration 0018)
  - `proposals.py` — `POST /v1/proposals/{id}/decisions` (ADR-0106): approve, reject or comment, run as
    `ProposalDecisionWorkflow` on queue `results` and waited for; the tool runner applies the governance rules
    (levels 0-1 `actions:approve_basic`, 2+ `actions:approve_elevated`, level 4 two people) where it stores the
    decision; audited without the comment; never executed. `pins.py` — `PUT`/`DELETE /v1/insights/{id}/pin`
    (ADR-0107, `insights:pin`): `InsightPinWorkflow` on queue `results`; a pin is the organisation's; a change audited
  - `tool_runs.py` — `POST /v1/tools/{tool_id}/runs` (ADR-0089): the version (named, else the pinned minor's newest;
    published only, ADR-0112), the params checked with `dcs_contracts.tool_manifest.params_errors` (pointers and rules, never
    values), audited, then `ToolRunWorkflow` as `wf:tool-run:<tenant>:<run ID>`; 202 without waiting
  - `connectors.py` — API sources (ADR-0118): `POST /v1/sources` (channel `api`) and `PATCH`'s settings, streams
    and credential, checked against the connector's newest `connector_version` (pointers, never values); the
    fields are sealed to the acquire worker's transit key (`dcs_vault.transit`, P-384) and stored by
    `StoreCredentialWorkflow`; no route returns one (`SourceOut.api` says only whether DCS holds it). `.../check`
    (`CheckSourceWorkflow`, waited for), `.../discover` (from the spec) and `.../sync` (a queued run, then
    `WorkflowStarter.start_exclusive` under the source's one sync ID; tests set `InlineWorkflows.running`);
    `GET /v1/connectors[/{id}]` for S-03's form. Tests seed a connector with `testing.seed_connector`; the
    transit pair `testing.TRANSIT_*` is in the test settings. A database source (channel `database`, ADR-0154) goes the
    same way with chosen `tables` for streams; routes for both check `SYNCED_CHANNELS`. `databases.py`: `look`
    (`DiscoverSourceWorkflow` through `WorkflowStarter.join`: 45 seconds at most, `looking` when it still runs), the
    sealed discovery opened in one thread, `choice_problems` (pointers, never a table's name); all of it for a database in
    an office too (`bridge.has_tables`). Changed settings set
    `config.settings_at` and delete the discovery: the worker ignores states kept before it. `certificates.py` (ADR-0166):
    what a database's server is trusted by (`config.tls`: a CA or a pin, parsed and written again; none: the public CAs;
    never unchecked), and `POST .../certificate`, the one it shows (`ServerCertificateWorkflow`, sealed). A setting the
    spec's `hosts` names changes only with the credential typed again (`sent_elsewhere`), and the hosts are sealed with it
    (`connector_spec.credential_hosts`): the worker's `given_for` refuses it for any other, so a test that seals a
    credential for Postgres, Odoo or WooCommerce adds `CREDENTIAL_HOSTS`. `certificates_testing` issues certificates and
    serves TLS. A source whose spec says `generated_key_pair` (ADR-0174) sends no credential: `POST /v1/sources` and
    `POST /v1/sources/{id}/key-pair` have the worker make its pair (`MakeKeyPairWorkflow`), and `database.public_key` is
    the public half, shown only while its `stored_at` is that of the credential DCS holds (`sources.public_key_of`).
    `ssh.py` (ADR-0175): a database reached through its owner's SSH server (`config.ssh`; the spec's `networks` has
    `ssh`): the line for its `authorized_keys`, and its host key, confirmed by a patch once `POST .../ssh-host-key` showed
    it; the server is one of the credential's hosts, and `POST .../key-pair` makes DCS's key to it
  - `oauth.py` + `routers/oauth.py` — the OAuth broker (ADR-0122): an `oauth2` source is created without fields,
    `needs_reauth`; `GET /v1/oauth/{provider}/start` keeps an `oauth_state` (migration 0020: ten minutes, single use,
    bound to org, person, source and provider), signs it (HMAC under `oauth_state_secret`) and seals the PKCE verifier
    to the transit key; `GET /v1/oauth/callback` refuses forged, borrowed, expired and used states, seals the code and
    waits for `ExchangeCodeWorkflow`; a refusal once the state is the caller's carries `source_id`. With
    `vendor_simulator_url` set, start uses the simulator's sign-in page and app. Tests replace
    `state.oauth_providers["hubspot"]` and set its client ID panel value; `testing.OAUTH_STATE_SECRET` signs states.
    `reauth.py` (ADR-0123): a callback that stored tokens `keep`s the source's `TokenWorkflow` (signal-with-start
    `stored`), the control worker `ensure`s one per OAuth source holding tokens at start; `sources.needs_reauth` (the
    control worker) turns an active source `needs_reauth`, audits it and notifies the roles holding `sources:write`
    once, then publishes `source.status`; `sources.host_key_changed` does the same with `error` (ADR-0175)
  - `source_schedules.py` (ADR-0125): an API or database source's schedule (`source.schedule`: null the panel's
    `wheels.api_sync_minutes`, `wheels.db_sync_minutes` or, for `connector_spec.WAREHOUSES`,
    `wheels.warehouse_sync_minutes`, `{"every_minutes": n}`, or off; never below
    `wheels.min_sync_minutes`) as a Temporal
    Schedule `sync:<tenant>:<source>` (an interval offset per source, overlap `SKIP`, paused with the source), kept in
    step by `SourceSchedulesWorkflow` (`ask` after a commit; the control worker asks for all at start; `schedules.keep`
    is shared with tools). A firing runs `ScheduledSyncWorkflow` on queue `control`: `sources.scheduled_sync` makes a
    queued run (trigger `schedule`) or says why not, then the sync as a child under the source's one sync ID.
    Freshness: stale once `last_sync_at` is older than the interval times `wheels.freshness_factor`; `view` gives
    S-01 and S-08 `schedule` and `freshness`; `SourceFreshnessWorkflow` (a schedule every 15 minutes) tells the
    `sources:write` roles once per episode (`source.stale`, `stale_notified_at`)
  - `hooks.py` + `routers/hooks.py` — webhook intake (ADR-0127): `POST /v1/hooks/{connector}/{org_id}/{source_id}`,
    public, read in the path's organisation only (`org_tx`): one 404 for every missing hook, 401 unsigned, 429 over
    `wheels.webhooks_per_minute` (Redis `count`), 413 over `wheels.webhook_max_kib`; the body and signature kept as an
    inbox document (`dcs_contracts.workflows`) in the staging prefix by hash, then `WebhookWorkflow` signalled (queue
    `control`: gathers keys, runs `ScheduledSyncWorkflow` with trigger `webhook` and the keys as `inbox`, drops them
    through `acquire.drop_inbox`). The signature is never checked here: only the acquire worker holds the secret.
    `POST /v1/sources/{id}/webhook-secret` makes one and returns it this once (`webhook_secret` credential, migration
    0022). Its S3 client is made at first use (`AppState.object_client`), so the API starts without credentials
  - `catalog.py` + `routers/catalog.py` — the connector catalog (ADR-0128, migration 0023): `read` checks the
    seeds, `load` writes them as the owner in platform scope (a dropped entry stays, `in_release` false; `enabled`
    is the operator's and never loaded); `GET /v1/catalog` matches `q` by trigram over each entry's `names` and text
    search over its words, `GET /v1/catalog/{id}` names a connector only when an active `connector_version` ships
    it. `catalog_candidate`: names the catalog did not know (P4-T3 writes them). The test cluster loads the
    release's seeds (`testing.bootstrap_cluster(catalog=...)`). `catalog_admin.py` + `routers/catalog_admin.py` are
    M-04 (ADR-0132, migration 0025): staff read every entry with its evidence, versions and a week's sync health
    (counts and reason codes), change only the operator's values (`enabled`, `operator_aliases`, `operator_notes`,
    `rate_per_second`, lower than the spec's; audited, never overwritten by a reload; aliases searched like the
    seed's names) and triage candidates (`merge` makes the name the entry's alias; audited without the name). The
    acquire worker reads `rate_per_second` (`activities.rate_override`) into `Limiter.for_source`
  - `bridge.py` + `routers/bridge.py` (ADR-0158, migration 0028): the Bridge's pairing codes (shown once, kept as an HMAC
    under `bridge_pairing_key`; `contracts/examples/bridge/pairing.json` fixes it for Go too), agents and revoking.
    The relay's login `dcs_control_bridge` keeps `bridge_agent` current, column by column, and cannot revoke or undo it; a
    trigger tells every replica (`NOTIFY dcs_bridge`). The relay leaves `bridge_event` rows; `BridgeSweepWorkflow` (every
    minute, queue `control`) writes them into the audit chain and tells people about an agent offline for a day.
    Tests seed agents with `testing.seed_agent` (the relay's login: control-api may not insert one) and jobs with
    `testing.seed_bridge_job` (the acquire worker's)
  - `bridge_fleet.py` + `routers/bridge_fleet.py` (ADR-0170): every organisation's paired computers for staff (M-06;
    `/v1/admin/bridge/agents`): one state each, worked out in SQL as `bridge.is_online` does, counts of what they read,
    never a computer's name or a label; a staff revoke takes a reason from a fixed list, is audited in the tenant's
    chain and tells its source managers (`bridge.revoked`)
  - `bridge_releases.py` + `routers/bridge_releases.py` (ADR-0169, migration 0030): the agent's releases for staff
    (`/v1/admin/bridge/releases`, `platform:bridge:read|write`): taken only when signed with a key of `bridge_update_keys`
    (`release_keys.py`), a version once; `rollout_percent` (0 at first), `paused`, `withdrawn` for good, audited; counts
    only. `dcs_contracts.bridge.releases` orders versions and places agents as Go's `release.go` does
    (`contracts/examples/bridge/releases.json`). `scripts/bridge_release.py` makes a release (KMS, or a key in a file) and
    a development key, and the folder the downloads address serves. Tests: `testing.signed_release`, `BRIDGE_RELEASE_KEY`;
    `tests/bridge/test_update.py` runs a whole update with real programs. A release may name installers (ADR-0181): `GET
    /v1/bridge/installers` answers S-07 with those of the newest release that is active at 100%, under
    `wheels.bridge_downloads_url`; `scripts/go.sh agent` builds a release's programs (`DCS_BRIDGE_VERSION`, its keys)
  - `bridge_sources.py` (ADR-0164): a Tally company as a source (channel `bridge`, one per company and organisation, by
    Tally's GUID), or a folder on a machine (`FOLDER_ADAPTERS`, ADR-0168: no settings, one source each, hourly by
    `wheels.folder_sync_minutes`; a firing that finds its machine away makes no run), or a database in the office (`sql`,
    ADR-0178: `catalog_id` is its engine, whose connector must be shipped; `tables` as a database source's; one source
    each; a change of machine sets `settings_at`), or an Access file or ODBC data source there (`odbc`, ADR-0180: its
    `catalog_id` is always `odbc`, whatever the driver is for). What asks whether a source has tables asks for
    `TABLE_ADAPTERS` (`dcs_contracts.workflows`), never for `sql`. `companies` asks the machine now (`ListTallyCompaniesWorkflow` through
    `WorkflowStarter.join`); the names stay in `bridge_job.result`, never in a workflow's answer, a log or the audit. `bridge.machine` finds a resource,
    `bridge.unreadable` says why a source cannot be read. `source_schedules`: an interval of whole days on a machine fires
    at night in the organisation's time zone (`at_night`), its job held out of office hours for `wheels.bridge_hold_hours`;
    a source on a machine is stale by the day, never sooner.
    `SYNCED_CHANNELS` are what S-08 syncs, `READ_CHANNELS` what DCS reads itself (a credential, the cap on syncs). A run
    whose `stats` has `files` handed files over: it counts no rows
  - `acquisition.py` + `routers/acquisition.py` — the Acquisition Router (§5.2, ADR-0129, ADR-0167, migration 0024):
    `route` is the rules, pure (API for a shipped connector with FULL/PARTIAL coverage; on the premises the Bridge where
    an adapter reads it, `catalog.adapter_of`; its database wherever it runs; a browser recipe; files). What this
    deployment can use for a tool is `Known.reads`, asked on every read (`available`, `offered`, `built`): the engine's
    connector shipped (`catalog.SHIPS`), or an adapter in `catalog.BRIDGE_ADAPTERS` (add it once S-07 makes sources of it; for `sql`
    also the engine in `BRIDGE_ENGINES`, which the web's `IN_OFFICE` copies: a test holds them equal); files always. `POST
    /v1/acquisition-plan` replaces the org's plan by the owner's list, keyed per tool (a connected item stays); a
    typed name is that entry only when exact, else the closest by trigram at `wheels.catalog_match_percent` is a
    suggestion the owner confirms, and the name a `catalog_candidate`. Below the score (P4-T3b), every such name
    at once goes to `NormaliseToolWorkflow` on queue `mapping` for three seconds at most, unless the panel's
    `fuel_lines.tool_normalisation` or the org's LLM processing is off; only an entry it was shown is kept, as a
    suggestion `by: model`. Tests answer through `InlineWorkflows.handlers`. Names are never logged or audited
  - `run_files.py` (ADR-0151): `RunFilesWorkflow`, daily, deletes tool-run files older than the panel's
    `engine_bay.run_file_days`; `source_schedules.syncs_under_way` counts an org's API syncs against
    `wheels.max_concurrent_syncs` (the sync route's 409 `syncs-busy`, a firing's `org_busy`)
  - `catalog.py` + `routers/catalog.py` — the connector catalog (ADR-0128, migration 0023): `read` checks the
    seeds, `load` writes them as the owner in platform scope (a dropped entry stays, `in_release` false; `enabled`
    is the operator's and never loaded); `GET /v1/catalog` matches `q` by trigram over each entry's `names` and text
    search over its words, `GET /v1/catalog/{id}` names a connector only when an active `connector_version` ships
    it. `catalog_candidate`: names the catalog did not know (P4-T3 writes them). The test cluster loads the
    release's seeds (`testing.bootstrap_cluster(catalog=...)`)
  - `keys.py` (`build_key_service`) and `consent_records.py` (`record_at`) import no route or workflow code, so
    workers that may not reach `tenant_rw` (the acquire worker) use them
- `services/data_api` — tenant-scoped FastAPI; every request goes through `TenantContext`. The Model explorer's
  `/v1/core` routes (ADR-0051) take every table, column and filter name from the CBM (`core_query`); values are bind
  parameters. `/v1/reviews` lists review items (ADR-0063); `/v1/drp` returns the latest Data Readiness Profile
  (ADR-0070); `/v1/mappings` reads spec versions and `/v1/dsl/validate` types one expression with `dcs_dsl.check`
  and offers completions from `dcs_dsl.catalog` (ADR-0071; a new DSL function needs a `CATALOG` entry); a live dry
  run's preview (`mapping.dry_run_preview`) is served to the person who asked, for an hour (ADR-0073); `/v1/tps`
  reads TPS versions (ADR-0074); `/v1/tools/{tool_id}/runs` and `/v1/results/runs/{tool_run_id}` read the tenant's
  `results` schema (ADR-0089: a tool's words are data, never HTML); `.../logs` gives `tools:manage` the latest
  attempt's log lines and `.../artifacts/{key}` streams a stored file, only from the key the runner writes (ADR-0102);
  `routers/insights.py` is T-06's (ADR-0107): `/v1/insights` (each tool's latest run unless `scope=all`, filters as
  bind parameters, a cursor; pins read in every run), `/v1/insights/{id}` (the share link) and `/v1/proposals`; a
  contract-test run is never read. data-api never writes: edits, decisions, pins and runs go through control-api
- `services/realtime_gw` — WebSocket fan-out of org-scoped events from Redis
- `services/sandbox_launcher` — the only holder of the container runtime (plan D4, ADR-0086), on a Unix socket only the
  tool runner mounts: `POST /v1/runs` takes one `RunSpec` (image by digest, limits under its ceilings, the run's
  ToolRunRequest, DRP and DB login; nothing else) and streams NDJSON events. `shape.py` holds the sandbox as Engine API
  bodies (tests read them field by field); `sidecar.py` is a stdlib script that holds the run's tmpfs volumes, relays
  the one DB port as `db` and prints `ready`. Imports `dcs_common` and `dcs_contracts` only (import-linter). Its tests
  use a fake daemon (`conftest.FakeDaemon`); `test_sandbox_docker.py` runs a hostile tool on a real daemon.
  `DCS_LAUNCHER_RUNTIME` names the runtime (`runsc`: gVisor, installed by `scripts/install_gvisor.sh`; ADR-0113); the
  launcher refuses to start where the daemon lacks it. The tool finds `db` in `/etc/hosts` (the sidecar's address):
  gVisor never reaches Docker's DNS. Docker tests take `DCS_TEST_LAUNCHER_RUNTIME` (CI and the build server: `runsc`).
  `DCS_LAUNCHER_BACKEND=kubernetes` (ADR-0114): the same request and events over a NetworkPolicy, a Secret and a Job
  per run (`k8s.py`: the shapes, read field by field; `runs_k8s.py`; `kube.py`, the API client: REST, logs, `exec`
  over a WebSocket), RuntimeClass `gvisor`; a pod is one network namespace, so no relay: the policy (the database's
  address and port only) is the boundary. The cluster's side is `infra/k8s/sandbox.yaml`; the build server's k3s
  (`scripts/install_k3s.sh`) runs `test_sandbox_k8s.py` where `DCS_TEST_KUBECONFIG` is set; tests use `FakeKube`
- `services/tool_runner` — runs a tool (queue `tools`, P3-T7b2). `credentials.py` (ADR-0087): each run's own Postgres
  login `<tenant>_run_<key>`, which inherits `engine_ro` without SET, two connections, until the deadline; made,
  ended and swept by the cluster login `dcs_engine_runs` (CREATEROLE, every `engine_ro` WITH ADMIN OPTION but
  neither INHERIT nor SET; bootstrap makes it, provisioning grants each new tenant's). Results live in the tenant
  schema `results` (migration 0014): written as `rw`, decisions append-only, read as `ro`, nothing for `engine_ro`.
  `ToolRunWorkflow` (ADR-0088): `tools.prepare` records the run once (a manifest above the Engine bay caps is
  refused, never cut down; `params_schema` checked), `tools.attempt` grants the login only when the manifest reads a
  view, sends the RunSpec over the launcher's socket (`launcher.py`), reads `/dcs/out` (`outputs.py`), always removes
  the sandbox and then drops the login, and keeps the results (`store.py`); reason codes and what is retried in
  `plan.py`; `tools.abandon` ends a run whose attempt never got through. A Schedule's firing starts
  `ScheduledToolRunWorkflow`: `tools.scheduled` names the release that runs, then a child run with default
  parameters (ADR-0103). `contract.py` runs and judges the contract test's cases (ADR-0111): no tool run, no
  sandbox minutes. An attempt's log lines go to
  `results.tool_run_log` up to the panel's `engine_bay.log_lines`, its changes to the org's channel as
  `tool_run.updated` (IDs and states only), and a kept result's files to `tenants/<t>/exports/tool-runs/<run>/`
  (`artifacts.py`, best effort) (ADR-0102). A second worker in the same process serves queue `results`:
  `proposals.py` stores people's decisions about action proposals (ADR-0106), `pins.py` the organisation's pins
  (`results.insight_pin`, tenant schema 0016; ADR-0107). Control DB login `dcs_control_tools`, which
  reads the org's toolkit (`tools.prepare` checks the entitlement: a denied run ends `failed`, `entitlement_<reason>`)
  and adds each exited attempt's sandbox seconds to `sandbox_usage` (migration 0017, ADR-0094).
  Tests use `testing.FakeLauncher`; `test_runs_docker.py` runs the reference tools end to end through the real
  launcher (built and pushed by `scripts/push_tools.sh`, imported by digest); `test_tool_sandbox.py` is the sandbox
  security suite (P3-T14): `hostile_tool/` goes around the Tool SDK, and each attack is blocked or the run killed, and
  asserted (a new sandbox rule gets a probe there). In compose it runs as `dcs` with group
  10001, the launcher's socket and no Docker socket; import-linter keeps the container runtime and the Tool SDK out
- `services/acquire_worker` — queue `acquire` (P4-T4b, ADR-0117): `SyncSourceWorkflow`, one per source
  (`wf:sync:<tenant>:<source>`): `acquire.begin`, `acquire.extract` (opens the source's credential, checks, reads each
  chosen stream into landing and Bronze with the Connector SDK, stores each stream as it finishes under Object Lock
  with a batch ID per attempt and a checkpoint beside it, writes the manifest; a retried attempt resumes from the last
  heartbeat's `done`, ADR-0126: `checkpoints.py`), the registry's `register_batch`, `acquire.commit` (cursors into `sync_state` from the stored
  manifest, only after the commit), `acquire.finish`; then profiles and mappings, as for files. A failed stream fails
  alone (`partial`). `buckets.py`: the SDK's buckets in Redis (every session to a vendor's API, the check's and the
  token probe's too, spends the source's quota; Redis away, this process's buckets). `egress.py`: every connection goes to an address checked when it is made (public only, redirects
  too, no proxies; `acquire_private_hosts` for the simulator, refused in staging and prod). Connectors ship as
  packages under the `dcs.connectors` entry points, recorded in `connector_version` at start. Control DB login
  `dcs_control_acquire` (migration 0019): its sources, runs, cursors and their own credentials only; no tenant DB, no
  model gateway, neither `control_api.tenant_rw` nor `registry` (import-linter). `credentials.py`:
  `acquire.store_credential` opens control-api's box with the private transit key and seals the fields with the
  tenant's key (ADR-0118); `acquire.make_key_pair` makes a source's own pair (`key_pair`; only its public half leaves,
  ADR-0174); `acquire.check_source` runs a connector's `check` with the stored credential. `oauth.py`:
  `acquire.exchange_code` opens the code's and verifier's boxes, exchanges the code with Authlib behind the egress
  guard (the token host only) with the panel's app, whose secret this login alone reads (migration 0020's policy; a
  `ConfigRegistry` with `secret_prefix`), and seals the `TokenSet` as the `oauth_token` credential (ADR-0122). With
  `vendor_simulator_url` set, the token endpoint and app are the simulator's and every connector's `base_url` is its
  `/api/<connector>`. Tests replay cassettes through `testing.Replaying` and the `Shop` connector; token endpoints are
  stand-in adapters; `test_simulator_flow.py` signs in, exchanges and checks through a real in-process simulator.
  `TokenWorkflow` (`wf:token:<tenant>:<source>`, ADR-0123) is an OAuth source's only refresher: `tokens.py`'s
  `acquire.refresh_token` before expiry and `acquire.probe_token` (the connector's `CHECK`), by the minutes the panel
  gives (`wheels.token_refresh_minutes`, `wheels.token_probe_minutes`, answered with each result, ADR-0151); a
  sync's 401 signals it `refresh` and waits for `token_answer` (one refresh however many ask, by generation); refused
  for good, it asks the control worker for `sources.needs_reauth` and waits for a sign-in. Its tests run on the
  time-skipping server with stand-in activities (`test_token_workflow.py`). Webhooks (ADR-0127): an extract with an
  `inbox` opens the `webhook_secret` instead of the sign-in, asks the vendor nothing, verifies each kept event
  (forged, unreadable, missing counted, never landed), orders them by `webhook_time` and dates the batch by its oldest,
  so the loader never lets a late or replayed event overwrite a newer read; `acquire.drop_inbox` deletes every version
  of the source's own inbox keys
  Database sources (ADR-0154, channel `database`, connectors from `dcs.database_connectors`;
  `ConnectorRegistry.of(channel, id)`): `egress.database_reach` gives the driver a checked address, and the source's `tls`
  as a certificate file while it connects (ADR-0166); `connectors.over_https` says which connector asks through a
  session instead (an API's, a warehouse's), and `SyncActivities.connector` gives every kind; `databases.py` the
  panel's limits (`wheels.db_*`); `discovery.py`'s `acquire.discover_source` keeps what a database holds sealed in
  `source_discovery` (migration 0027; a table's name never crosses Temporal); an extract reads the source's chosen
  `tables`, and keeps a table's changed state itself when it landed nothing. Extracts run on queue `acquire-syncs`
  (`contracts.SYNC_TASK_QUEUE`, the same process), so short work never waits for them: a test's worker serves both.
  `tunnel.py` (ADR-0175): a source with `config.ssh` is reached through its owner's SSH server (asyncssh, in a thread of
  its own per session; the server through the egress guard, known by its confirmed host key), with the source's `ssh_key`
  credential, made here; its reasons are `ssh_*`, and another host key asks the control worker for
  `sources.host_key_changed`. Tests use `ssh_testing.bastion`; `test_openssh.py` runs the machine's own `sshd`.
  Paired machines (`bridge.py`, ADR-0160 §7, channel `bridge`, `config` `{adapter, agent_id, resource_id, settings}`):
  a branch of `SyncSourceWorkflow`: `acquire.bridge_ask` writes the run's one `bridge_job`, `bridge_wait` (queue
  `acquire-bridge`) until it is answered or given up (`given_up`'s reasons), `bridge_collect` joins its pieces into files
  (`BrokenAnswerError` for anything that is not what it says), `sources.drive_files` with channel `bridge` makes them
  uploads, `bridge_commit` keeps the reader's state, `bridge_drop` always runs. An adapter is a `BridgeReader` in
  `worker.READERS`; tests use `testing.Books` and `testing.answered`. `tally.py` (ADR-0163): `TallyReader` says which days
  are asked for (`wheels.tally_*`) and makes an answer one ZIP, a `BridgeBundle` (`tally-bundle`), which the parse worker's
  `formats/tally.read_bundle` reads as one export: every row has a `_key` that is the same in every read, a ledger the
  `_group` of Tally's own it sits under. `folders.py` (ADR-0168): `FolderReader`, for `files` and `report_spool`: a job
  names the last one whose files DCS kept (`kept_job`), each file is an upload under its own name (a FoxPro table with its
  memo file one ZIP), and `BridgeAnswer.left` says what the machine left and why. A printed report is any text the parse
  worker knows for one (ADR-0168 §7): `printout.py` takes printer's codes out and tells it from other text,
  `formats/printed.py` reads its tables by rules alone, never a model; what is no row goes to `quarantined rows` with its
  reason. A real report it reads wrongly becomes a file of `services/parse_worker/tests/corpus/printed`. A database in an
  office (ADR-0178) hands over no files: `TablesReader` only asks what it holds; then `table_syncs.py`'s
  `acquire.bridge_tables` writes a `ReadTable` job per chosen table (two waiting at most) and `acquire.bridge_extract` makes
  one batch of the answers, as a database's (`batch.py`, `SyncActivities.close_tables`; manifest channel `DATABASE`).
  `tables.py` is pure: the SDK's `TableReader` runs once over a table that notes what it is asked (`plan`: the job) and once
  over the answer (`Answers`), so nothing about how a table is read is decided twice. Tests use `tables_testing`
- `services/transform_worker` — queue `transform`: runs `dcs_transform` for an accepted spec (ADR-0047), one load
  at a time, and `ReplayWorkflow`, which rebuilds core from Bronze with a TPS version in one transaction (ADR-0068;
  a refusal sends `core.replay_refused`, ADR-0074);
  queue `dry-run`: dry-runs any version and keeps the summary in its `dry_run` column (ADR-0062), and runs
  `MappingTrialWorkflow`, the Workbench's dry run of an unsaved spec, whose rows and summary go to
  `mapping.dry_run_preview`, never through the workflow (ADR-0073). After
  each load and replay it snapshots the DRP and publishes `drp.updated` (ADR-0070); a new snapshot also
  asks for the toolkit's assessment through `assessment.request` on queue `control` (ADR-0092 §6). Its
  Control DB login `dcs_control_transform` reads tenant keys (it derives the keys that protect core from them),
  panel values, `rw` credentials and the org's base
  currency (its business profile, ADR-0058) only; no model gateway
- `services/mapping_worker` — queue `mapping` (ADR-0049, ADR-0050): profiled dataset → Mapping Spec version. An
  API stream's or database table's later dataset first carries its stream's mapping (`dcs_transform.carry`, ADR-0120:
  a draft, dry-run, accepted while auto-acceptance is on; one lacking a needed column, or whose key the source has
  changed, is mapped afresh for review). The key a batch's manifest names (`Dataset.key`, ADR-0155) is the source key,
  before any guess and the model's. Else a
  mapping template first (`templated`, ADR-0067: a known export gets the template's version, with no classifier and
  no model). Otherwise rules first (`classify`, `rules`: timestamps through `parse_datetime`, a date kept with a time as its
  day in the business's time zone (ADR-0180), subtotal row filters,
  children the rows cannot fill left out, the records a row names as parents; `wide`: a sheet with a column per
  month is read as its unpivot, Mapping Spec v2; ADR-0066), with a local embedding model's similarity as the second
  signal (`embeddings`, `similarity`, ADR-0060: pinned and checksummed, in the image's `mapping` target; `make
  model` fetches it for tests). Then the model through the gateway (`prompting`, metadata only; it breaks the
  classifier's ties; each field it writes is typed, and mended from the rules when it does not fit, ADR-0080), then
  `spec` compiles and decides (τ_auto), after `customers` gives a row that creates a person and a membership its
  party, the customer (ADR-0101). `links` (ADR-0193) writes a table's declared foreign keys as `ref_of`, above what the
  rules and the model say; such a table is mapped after those it refers to (`WAITING`, asked again by the workflow), and
  a person's acceptance moves the references of the tables DCS accepted itself (`relink`, then a replay from the first
  batch concerned). Confidence is calibrated (`calibration.json`, ADR-0061); what only the
  model proposed is capped below τ_auto. `tests/mapping_benchmark` measures classification and field F1 and
  replays the step on the corpus, its look-alike traps (`f_lookalikes`) included, against
  `fixtures/corpus/labels.json` and a recorded model run (ADR-0059, ADR-0061, ADR-0080): keep its floors; it fails
  when `calibration.json` is stale (`DCS_UPDATE_GOLDEN=1`). A new recorded run is billed: ask.
  `test_acceptance.py` (ADR-0081) dry-runs every corpus table's version, or the scripted review in `review.json`
  (one entry per shape, each saying why; `waits` for what a later phase builds): a table that stops loading, or an
  entry no table needs, fails it.
  `activities` stores every new version as a draft (`store`, `auto_acceptable` keeps the decision); after the
  transform worker's dry run, `decide_version` accepts it if it may be, and an auto-accept records the TPS version (ADR-0068) and starts the load. A draft that
  stays one, or an unmapped dataset, gets a review item in the same transaction (ID: UUIDv5 of kind and subject, payload
  without values; ADR-0063); `record_decision` records a person's decision (idempotent per person; an accepted
  version supersedes the live one and the workflow replays core from the dataset's batch instead of loading,
  ADR-0072), `save_edit` keeps a person's Workbench edit as the next draft (`edits.py` sets who decided each field),
  and `remember`
  keeps the fields of a version a person accepted in Mapping Memory (`memory`: header and semantic type embedded by the
  same model, a signature without values; never auto-accepted versions). `map_dataset` recalls them for near-identical
  headers (cosine ≥ 0.9), and `classify` reads them as name scores. `normalise.py` (ADR-0129 §5):
  `normalise_tool@v1` for a tool name an owner typed, with the closest catalog entries (catalog data only); an
  answer is kept only if it is one of them, any trouble is `skipped` or `failed`, never raised; the fake
  provider's `dev_model` answers each task's stand-in (`normalise.dev_answer`: case and spaces folded). Control DB login `dcs_control_mapping`; the provider is `DCS_LLM_PROVIDER` (`fake` in dev and CI). Both workers reach tenant DBs
  through `control_api.tenant_rw`
- `apps/web`, `apps/admin` — Next.js customer app and staff console; the admin console is the control panel,
  grouped by car part (Dashboard, Cabin, Chassis, Body, Electricals, Trims & options, Wheels, Fuel lines, Engine bay,
  Switchgear, Locks & keys). New phase pages go under their part in `apps/admin/lib/nav.ts`. M-09 `/tools` (Engine
  bay, ADR-0112) keeps which actions a version offers in `lib/tools.ts` and writes through `app/actions.ts`. M-04
  `/connectors` (Wheels, ADR-0132) keeps its filters, health tones and the rate's check in `lib/registry.ts`. M-06
  `/bridge` (Wheels, ADR-0170): the fleet, its filters in the address, and the agent's releases (`lib/bridge.ts`). The web app's Mapping
  Workbench (D-03, `studio/mapping`) keeps its spec logic in `lib/mapping.ts`, writes through the server actions in
  `actions.ts` and draws with `components/mapping/` (React Flow, CodeMirror: client components, tested with stand-ins).
  D-04 `studio/reviews` ranks review items in `lib/reviews.ts` and decides versions in bulk through the one-version
  route; D-09 `studio/readiness` reads the DRP with `lib/readiness.ts` (ADR-0075). T-05
  `toolkit/tools/[toolId]/runs/[runId]` (ADR-0090): `components/insights/` draws InsightResult blocks, one renderer
  per type in `blocks.tsx`, and each insight's evidence as links into D-07, built only from CBM-shaped names and
  UUIDs (ADR-0105; `lib/insights.ts` holds their types and helpers); its proposals in `proposal-card.tsx`, decided
  through `app/(app)/insights/actions.ts` with the controls `lib/proposals.ts` offers by level (ADR-0106); a run not over yet is followed by `LiveRun` (events, polling only
  while the socket is down), its log shown to `tools:manage`, and its files downloaded through
  `app/api/tool-runs/[runId]/files/[key]` (ADR-0102); charts only through `VegaChart` (vega-embed with `ast: true`,
  `vega-interpreter` and a loader that refuses everything: the CSP has no `unsafe-eval`), Markdown only through
  `Narrative` (no HTML, no images, in-app links only); a tool's words are always text. T-01 `toolkit/recommendation`
  (ADR-0095): `lib/recommendation.ts` says which action each tool offers (`actionFor`); the API decides every one.
  T-02 `toolkit/marketplace` and T-03 `toolkit/tools/[toolId]` (ADR-0097): `lib/marketplace.ts`; T-03 reuses T-01's
  `ActionView`, and marks requirements only when the latest assessment read the version offered. T-04 `toolkit/mine`
  (ADR-0099): `lib/mytools.ts` draws the run form from `params_schema` (plain fields, else JSON); the runs route
  checks the parameters again. Its schedule editor (ADR-0103 §5) builds a cron from a few choices and checks it with
  `cronProblem`, the API's rules in the API's words (keep the two alike); `minutesView` shows the month's sandbox
  minutes against the quota (ADR-0104). T-06 `insights` (ADR-0107): `lib/feed.ts` reads and writes the filters in
  the address (a GET form) and the data-api query; `components/insights/feed-view.tsx` draws each insight with
  `InsightView` under its tool, run and pin, with Copy link (`/insights/{id}`, members only) and Pin
  (`insight-controls.tsx`), and the open proposals with ADR-0106's card. H-01 (`app/(app)/page.tsx`, ADR-0108) reads
  the other pages' routes, each with its permission and only once the workspace is active; `lib/home.ts` counts its
  tiles, attention tasks and toolkit summary (never a guessed figure), `components/home/` draws them.
  API sources (ADR-0121): S-03 `sources/new/api/[connector]` draws its form from the connector's spec
  (`lib/connectors.ts`: key auths, the API's credential rules, the settings through T-04's `paramFields`, reasons'
  words); connect, then the sign-in is tried; a credential lives only in the form until a server action sends it, then
  is cleared. S-08 adds a Streams tab and `components/sources/api-source-controls.tsx`, and a Schedule tab (`ScheduleSettings`, ADR-0125; S-01's freshness badges from `freshnessView`; below it
  `WebhookSettings`, ADR-0127: the source's webhook URL and a signing secret `createWebhookSecret` returns once, held
  in memory only); S-09 an API sync's steps
  (`syncSteps`) and its streams' counts. OAuth (ADR-0122 §9): S-03's "Sign in with <provider>" creates the source and
  `startSignIn` sends the browser to the provider; `app/oauth/callback/route.ts` passes state, code and error to
  control-api and returns 303 to the source with `signin`/`reason`, which `signinNotice` turns into fixed words (only
  a table's own keys); S-08's `SignInControl`. A source waiting for a new sign-in (ADR-0123) leads H-01's Sources
  tile and attention tasks (`signInDue`); S-01 and S-08 refresh on `source.status`. S-02 `sources/catalog` (ADR-0144):
  `lib/catalog.ts` reads the search from the address and says what each system offers (`offerFor`: Connect, its
  database, DCS Bridge or its exports, by what this deployment has, ADR-0167); `requestConnector` sends a name the catalog lacks to `POST /v1/catalog/requests`; T-01's and T-03's
  unlock links (`UNLOCK_HREF`) lead to it. O-02 `onboarding/tools` and O-03 `onboarding/plan` (ADR-0145): `lib/plan.ts`
  keeps O-02's list (`ToolDraft`; `ask` where the owner's deployment decides) and words O-03's items (`actionFor`,
  `channelLine`, `otherWays`: links where the API says `available`); a suggestion is taken only by the owner
  (`takeSuggestion`); the checklist is `PATCH /v1/acquisition-plan/{item_id}`, which S-03, S-04 and S-07 call when opened
  with `?plan=` (`planItem`, `connectPlanned*`). H-01 names a paired computer once it is `overdue`, never one merely off
  for the night. O-05
  `onboarding/status` (ADR-0146): `lib/onboarding.ts`'s `stages` from the APIs H-01 reads, `hidden` where the person
  may not read one; `LiveRefresh` on the events that move a stage. S-04 `sources/new/database/[connector]` (ADR-0156,
  ADR-0176): `lib/databases.ts` fills the spec's snippet in the browser (each engine's quoting in `SNIPPETS`, a test fills
  every shipped spec's; the password never travels for it), words a database's reasons (`databaseReason`; a warehouse's in
  `WAREHOUSE_REASONS`) and keeps the tables chosen (`Picks`); in `components/sources/`, `database-tables.tsx` is the
  chooser on S-04 and S-08's Tables tab, `database-connection.tsx` the form both share (`useWhere`: the settings, and
  directly or through an SSH server; `elsewhere` asks for the credential again) and S-08's settings, `database-server.tsx`
  what an owner does at their own server (`SshServer`, `ServerTrust`, `KeyPair`): DCS tests nothing while one of them
  waits. `isSynced(channel)` is an API, a database or a paired computer; a database's runs and tabs say tables and
  datasets, not streams. S-07 `sources/bridge`
  (P5-T8b, ADR-0164): `lib/bridge.ts` words a computer's state (`machineState`), its reasons (`bridgeReason`: a new reason
  of the agent, the relay or the worker needs words, a test checks) and a company's form, a folder in words of its own
  (`isFolder`, `FOLDER_REASONS`, ADR-0168) and a database too (`isDatabase`, `OFFICE_DATABASE_REASONS`, ADR-0178; an Access file or data source: `ODBC_REASONS`), whose
  tables are chosen on S-08's Tables tab (`chosenTables`, `readTables` in `lib/sources.ts` serve both kinds of database);
  `components/sources/` `bridge-computers.tsx` offers the installers (ADR-0181), pairs, lists, asks for the companies,
  reads a folder or a database and removes, `bridge-settings.tsx` is S-08's. A synced source
  whose syncs hand files over (a drive, a computer) has two kinds of runs: `readsFile` tells them apart on S-08 and S-09
- `contracts/bridge/v1/bridge.proto` (ADR-0157) — Bridge Protocol v1 between the Bridge Agent (Go, on a client's machine),
  the relay (Go) and the acquire worker: rules beside the fields (protovalidate), no field for SQL, a command, a path or
  an address, reasons as enums, never an organisation (the certificate says it). `scripts/go.sh` runs all of Go's work
  (`make`, CI's `go` job and the build server's gate call it): `codegen` writes `packages/go/bridge_protocol/bridge/v1` and
  `dcs_contracts/bridge/v1/bridge_pb2.py(i)`. `packages/go/bridge_protocol` adds `Check` (both ends call it on every
  message), `HasUnknown`, `Minor` and `MaxMessageBytes`; `boundary_test.go` pins, with a reason each, every text or bytes
  field DCS can send a machine. Examples, valid and hostile, are in `contracts/examples/bridge/messages.json`
  (`DCS_UPDATE_GOLDEN=1 go test`). Released contracts only grow (`scripts/go.sh baseline` at the gate). `packages/go/tools`
  pins buf, govulncheck and go-licenses apart from what ships. Python needs the extra `dcs-contracts[bridge]`
- `services/bridge_relay` (ADR-0159) — the Bridge Relay, Go: `internal/identity` (an agent is its certificate's URI),
  `ca` (the agent CA: a KMS key, or `Dev`'s folder outside staging and production), `store` (the Control DB as
  `dcs_control_bridge`, one organisation per transaction), `settings` (panel values; `defaults.json` is written by
  `scripts/bridge_settings.py`: run it after changing a `wheels.bridge_` setting) and `relay` (`transport.go`: TLS, then
  gRPC; `pair.go`; `session.go`: one agent's connection, a single writer). A connection is the agent's while
  `bridge_agent.connection_id` names it; Postgres's `NOTIFY dcs_bridge` has the session ask again. Jobs (ADR-0160,
  migration 0029): the acquire worker writes a `bridge_job`, the relay moves it along and can neither make nor change one
  (`jobs.go`, `store/jobs.go`); a piece goes to staging (`internal/staging`, `dcs_contracts.workflows.bridge_chunk_key`,
  `contracts/examples/bridge/staging.json`), is counted, then acknowledged. `fallback.go`: the same calls over HTTP/1.1 and
  a WebSocket. Its unit tests run real
  TLS over an in-memory store (`fakes_test.go`: keep it like `store`); `tests/bridge` runs `integration/` on a real
  Control DB (needs Go). Logs through `bridge_protocol/jsonlog`, whose redaction rules are dcs_common's
  (`contracts/examples/bridge/redaction.json`: change both). Compose's `bridge-relay`, port 8443
- `bridge_agent` (ADR-0161) — the Bridge Agent, Go, `dcs-bridge`: runs on a client's machine, Windows or Linux, no cgo.
  `internal/vault` (files sealed under a key DPAPI or a 0600 file keeps), `config` (`agent.json`, the installer's),
  `settings` (the owner's: allowed resources, proxy, pause; never sent to DCS), `identity`, `link` (gRPC or the WebSocket,
  proxies; TLS to the relay itself), `spool` (`Disk`, SQLite, each row sealed; `Memory` for tests), `work` (an `Adapter` per
  kind of software; what a job may touch is looked up in `settings`, never read from the job; `Output.Part` cuts,
  compresses, hashes; `Output.Rest` between two questions), `policy` (DCS's last word: the office's hours), `throttle`,
  `page` (the owner's page on 127.0.0.1, `web/`: plain files, text only, words for every state and problem, which a test
  checks; its key), `agent` (the loop, `session.go` one connection, `status.go` the problems the local page words). Tests run on `synctest`'s fake clock and against
  `relaytest`. A `_windows.go` file is linted with `GOOS=windows` (`scripts/go.sh` does) and tested by CI's
  `agent-windows`. `tests/bridge/bridge_programs.py` builds and runs the programs for the integration tests.
  `internal/tally` (ADR-0162): the companies open in Tally (TDL's Company collection), *List of Accounts* and *Day Book* per
  month, passed on byte for byte and read on the way (`walk`): an answer about another company, other days or cut short is a
  `trouble`, an empty export has no part; one question at a time per address, private addresses only. `internal/tallysim`
  and `cmd/tally-sim` stand in for TallyPrime from a folder of exports per company (never installed; a changed file moves the
  alteration numbers); a real TallyPrime is not checked yet (P5-Q3).
  `internal/update` (ADR-0169): `Keeper` (`dcs-bridge run`, the installed program: starts `dcs-bridge work`, itself or a
  release in `<data_dir>/update/`, checks signature and hash before every start, goes back when a release does not connect;
  its words with the agent never change), `Updater` (in the agent: follows the relay's offer, downloads, waits for the
  update hours), `trust.go` (`Keys`, set by the build); `start.go` alone may start a program (`forbidigo`).
  `internal/install` (ADR-0182): `prepare`, which the MSI runs before the service starts, and `Wipe`, all the agent keeps,
  by its own names: **a new file the agent keeps goes into `wipe.go`'s lists** (`tests/bridge/test_agent.py` checks).
  `internal/access`: whose a file is on Windows, where every user may write in `ProgramData`; what no administrator owns is
  not believed.
  `packaging/` (ADR-0183): `linux/nfpm.yaml` with its two scripts, `windows/dcs-bridge.wxs` for WiX 7 with `build.ps1` and
  `sign.ps1` (Windows only: CI). `scripts/go.sh agent` builds a release's programs and their `NOTICES-<system>.txt`,
  `packages` the deb and rpm. `internal/installed` (tag `installed`) installs, pairs, updates and removes the real thing on
  a computer of its own; `scripts/ci/bridge_installers.sh` runs it. A release: `docs/runbooks/bridge-release.md`.
  `internal/database` (ADR-0177): a database in the office (PostgreSQL; MySQL and MariaDB, ADR-0184, whose values are
  written into a statement as numbers or hex digits; Oracle, ADR-0187; SQL Server, ADR-0188; an `engine` each), in a
  read-only transaction a page (SQL Server has none: `SELECT`s alone, never committed; `release`: the database keeps
  nothing while a page goes on its way, ADR-0192) and pages held in memory; `pooled.go` is the session over
  `database/sql`'s drivers, `catalogued.go` reads an engine's own catalogue. Its statements
  (`statements.go`) are the connectors' own, which `contracts/examples/bridge/read_plans.json`, `oracle_plans.json` and
  `mssql_plans.json` hold both to (the connectors' tests write them with `DCS_UPDATE_GOLDEN=1`), and
  `tests/bridge/test_databases.py`, `test_mysql_databases.py`, `test_oracle_databases.py` and `test_mssql_databases.py` (a
  real server on x86 only: CI; its stand-in everywhere) compare every value with the connector's (`database_jobs.py` has
  the agent do jobs there). What an engine's owner has to do first is in the page's `ENGINES`. `internal/lan`: addresses
  of the office only, checked when connecting; Tally's reader uses it too.
  `internal/odbc` (ADR-0179): what an ODBC driver knows of a data source, asked in a process of its own (a `Source` behind
  `Converse`, a `Client` in the agent; `manager.go`, `questions.go`: Windows' driver manager without cgo, Linux' unixODBC
  with it, `manager_linux.go`, ADR-0189); `database/odbc.go` is the adapter: an Access file or a System DSN, the
  statements of any database, `guessKey` where a driver knows no keys. `update.Helpers` starts the process: the agent's
  own program (`dcs-bridge odbc`), or, for 32-bit drivers and for all of Linux', `cmd/dcs-bridge-odbc`, which
  `scripts/go.sh agent` builds and embeds (tags `odbc32`, `odbcunix`: the agent itself stays without cgo; `go.sh odbc`
  builds Linux' for its own processor alone). `odbctest` is a driver over SQLite for every system's tests; on Windows they
  read `testdata/*.mdb` with its real ones (`DCS_ODBC_HELPER32`: the 32-bit program, as CI's `agent-windows` makes it).
  Only an index of Access' counts as a key without asking the data (`partly`). `tests/bridge/test_odbc_databases.py` reads
  a PostgreSQL through both of its drivers (`DCS_TEST_ODBC`: they must be there). `cmd/dcs-bridge/sources.go` offers the
  adapter where a helper can run; the tag `odbcstandin` builds an agent for `tests/bridge` whose Access files are SQLite's
  (ADR-0180), never one to install.
  `internal/folder` (ADR-0168): a folder's new and changed files, for both kinds of folder: each once it holds still, the
  oldest first; `ledger.go` remembers what was sent and by which job, and counts only a job DCS says it kept; no file name in
  a log; `share_windows.go` signs in to a share.
  `tests/bridge/test_tally_core.py` takes two companies from the simulator through agent, relay and every worker to core,
  `test_folder_core.py` a folder and printed reports, `test_database_core.py` a PostgreSQL, `test_access_core.py` an
  Access file (`ODBC_STAND_IN`); `bridge_business.py` is every worker's work, for all of them. Every program started by
  `bridge_programs.py` has its log searched for what `hush()` was told (a new secret of a test goes there; ADR-0191).
  `test_chaos.py` (P5-T12): a `Line` that is slow, breaks and leads to another relay. `scripts/go.sh fuzz [20s]` runs
  every fuzz target of Go's; `FuzzReadTable`: a new engine or field of a job goes there
- `packages/ts/{ui,api-client,cbm,config}` — design system, generated API client, generated CBM types, shared config
- `tests/e2e` — Playwright: a journey per phase (`specs/phaseN.spec.ts`, CI's `e2e-smoke`) and demos (`demo/`, by
  hand). The `staff` setup project does the staff's first login, once per stack; specs work as staff through
  `staffContext`. CI and the build server run Playwright in its own image (`mcr.microsoft.com/playwright`, tag kept
  with the locked version). Phase 3's journey imports the tools `scripts/push_tools.sh` pushed (`E2E_TOOLS_FILE`) and
  snapshots each T-05 block by `data-block` from `tools/showcase`, the contract's example (ADR-0115): a renderer
  change re-records its image with `--update-snapshots`. Phase 5's journey needs an office beside the stack
  (`office/compose.yml`, `make office`): a computer with DCS Bridge and the Tally simulator, and a shop's database
  behind an SSH server; `office/hands.ts` is what its owner does there
- `infra/keycloak` — realm-as-code; `infra/` compose support files

## Windows notes
`make` is not installed by default on Windows. Use `winget install ezwinports.make` (or run the equivalent
commands from the Makefile by hand). Python is managed by `uv`; Node packages by `pnpm` (`corepack enable`).
