# Phase 2 Plan — Floor 2a: Profiling, CBM, LLM Mapping, Transform

Spec references: §0, §2 (LLMs propose, deterministic code executes), §6.1–6.5, §6.11, §8.6, §9 (D-03, D-04, D-07,
D-09, M-07, M-08, M-11), §10.2, §11.1 (`llm_call`), §11.2 (`mapping`, `stg_*`, `core`, `core_quarantine`, `drp`,
`engine_api_v1`), §13 Phase 2, §14.3, §14.5, §17.2, §17.3, §17.8.
Founder rules in force: ADR-0011 (operator-owned values are panel settings), MFA always on, ADR-0012 regions, F2 (Amazon
Bedrock, one open-weight model in every region, model and effort in the panel, no self-hosted model), ADR-0038 (the tenant's
`llm_processing` choice is read before every call).

**Objective:** raw datasets become rows in the canonical `core` schema through templates or LLM-proposed,
human-reviewed, compiled mappings; a basic Data Readiness Profile (DRP) is produced.

**Out of scope:** entity resolution, data quality beyond the dry-run's checks, graph, events and schema drift (P7,
§6.6–6.10); API connectors (P4: this phase only defines the template format they will use); FX rate feeds (question 3).

**Status: approved by the founder (BHASKAR2411) on 2026-12-08: "phase 2 go".** The model (GLM 5) and the $70
benchmark cap were decided the same day (questions 1 and 2). Questions 3 to 5 run on the proposals below as interim
answers, recorded as P2-Q1 to P2-Q3 in `docs/OPEN_QUESTIONS.md`, until the founder answers.

## 1. Architecture decisions (approve or change)

| # | Decision | Why | Alternative |
|---|---|---|---|
| D1 | **The CBM is code.** `dcs_cbm` gets Pydantic models for every §6.3 v1 entity (11 domains, about 70 tables): each field with its type, description, synonyms (English, Hinglish, regional: `party_name`, `bill_no`, `narration`, `vch_type`), PII class and a "tools commonly need it" flag (for the DRP). One generator (`make codegen`) writes the tenant migration for `core` and `core_quarantine`, the field dictionary (`contracts/cbm_field_dictionary.v1.json`), the `engine_api_v1` views (explicit column lists, no PII columns) and TS types (`packages/ts/cbm`). CI fails when a generated file differs from the models. | §6.3: one definition, four outputs that cannot drift apart. | Hand-written SQL and types |
| D2 | **Transform DSL in `dcs_dsl`**: a Lark (MIT) grammar for exactly §6.4's functions plus `filter`, `unpivot`, `ref(entity)`, `regex_match`; an AST; a type checker against CBM field types; a compiler to DuckDB SQL (Bronze → silver) and Postgres SQL (silver → core). Values are always bound parameters and identifiers come from the dataset's own column list, quoted; nothing is evaluated. Amount and date parsing (Indian grouping `1,00,000.50`, `1.000,50`, `(500)`, `Cr`/`Dr`, `%d-%b-%y`, Excel serials) are SQL macros with the same results in both engines, checked against one shared table of cases. | §6.4: the DSL is the only thing an LLM may write; compiling to SQL keeps execution deterministic and fast. | A Python interpreter of the AST (slower, and closer to "executing" model output) |
| D3 | **Model Gateway is a library, `dcs_model_gateway`, used only by the mapping worker.** Adapters: Bedrock (default, F2: one open-weight model, through the Converse API of boto3's `bedrock-runtime`), OpenAI-compatible (covers Groq and vLLM, and a later self-hosted copy of the same open model) and `fake` (dev and CI: deterministic, recorded responses). The answer is checked against the JSON schema, with one repair retry; a refusal or a second invalid answer becomes a review item. Prompt registry: versioned files in the package (`prompts/<task>@vN.yaml`); each call records its prompt version. Every call is metered into the Control DB's `llm_call` (§11.1), cost from a price table in the panel. Response cache keyed by (prompt version, model, masked-input hash), per tenant only. Before every call the tenant's `llm_processing` mode is read (ADR-0038): `off`, and `self_hosted_only` (no self-hosted model, F2), mean templates and rules only. | One place for providers, masking, metering and the kill switch. A separate service would add a network hop and a second deployment for one caller. | A `model-gateway` service |
| D4 | **An import-linter rule keeps the LLM out of execution**: `dcs_dsl`, `dcs_transform` (compiler execution, loaders, replay) and data-api may not import `dcs_model_gateway`, `anthropic`, `openai` or Bedrock's runtime client. Checked in CI. | Acceptance criterion 2, enforced by the build. | Code review only |
| D5 | **Embeddings run locally**: fastembed (Apache-2.0, ONNX on CPU) with `BAAI/bge-small-en-v1.5` (MIT, 384 dimensions) in the mapping worker image. It embeds metadata only: the field dictionary, column signatures (name, type, semantic type, stats) and Mapping Memory entries, stored in pgvector (already in the Postgres image). *P2-T4b (ADR-0060): run with onnxruntime and `tokenizers` instead of fastembed; entities and dataset headers are embedded, in memory; pgvector comes with Mapping Memory (P2-T8b2: Control migration 0011, the extension created by `bootstrap`).* | No data or cost per call leaves the platform; same vectors in CI as in production; works when `llm_processing` is `off`. | Bedrock Titan Embeddings (network, cost, per-region availability) |
| D6 | **Masking before any prompt** (§6.4, §8.6): at most 20 sample values per column; columns profiled as PII get format-preserving tokens (keyed HMAC per tenant: `name_7f3a`, `+91XXXXXX1234`); `SENSITIVE_PII` columns (PAN, Aadhaar-like, bank accounts) send no values at all. A scanner test runs every logged prompt through the PII detectors and the corpus's known values and fails on any raw value. | Privacy floor; testable. | Values unmasked for "low-risk" columns |
| D7 | **Deterministic core IDs**: `id` is a UUIDv5 over (tenant, entity, source, stream, source primary key), not the SPEC's time-based UUIDv7, so a replay gives byte-identical rows (the determinism test). Entity resolution (P7) picks a survivor among these IDs. `ingested_at` and `batch_id` are left out of the determinism hash. **Built as UUIDv8 over SHA-256 (ADR-0045):** Postgres has SHA-256 without `pgcrypto`, SHA-1 only with it. | §13 P2 asks for byte-identical replays; v7 IDs change on every run. Recorded in an ADR. | v7 plus a separate stable key |
| D8 | **Mapping flow**: tenant schema `mapping` (`mapping_spec`: version per dataset, status `DRAFT`, `AUTO_ACCEPTED`, `ACCEPTED`, `REJECTED` or `SUPERSEDED`, the spec validated against `contracts/mapping_spec.v1.json`, compiled SQL, confidence, decided by; `tps_version`). `MappingWorkflow` on a new queue `mapping` (mapping worker) starts after profiling: template → classification → field proposals → validation (type check, dry-run on 1,000 rows, basic assertions) → decision (τ_auto from the panel, default 0.90; dry-run must pass) → review item, or acceptance → `TransformWorkflow` on queue `transform` (transform worker, no gateway) compiles and loads. | §6.4 step by step; the two queues make the D4 boundary a process boundary too. | One worker |
| D9 | **Loading**: DuckDB reads the dataset's Bronze Parquet with credentials scoped to the tenant (as data-api does), runs the compiled DuckDB SQL and writes `stg_<source>.<dataset>` with Postgres COPY; compiled Postgres SQL upserts `core` by `(source_id, stream, source_pk)` (`hash_id(...)` when the source has no key). Unmapped columns stay in `attributes`; rows that fail a cast go to `core_quarantine.<entity>` with a reason. Sensitive identifiers are encrypted per field with the tenant key (`dcs_vault`); employee names and IDs are pseudonymised (keyed HMAC, reversible map in `core.pii_vault`, restricted) (§8.6). Incremental by batch: only new or changed rows (source key + row hash). **As built (ADR-0046):** staging uses temporary tables instead of `stg_*`, changed rows are found by comparing values instead of a stored hash, and encryption and pseudonymisation are P2-T9c. | §6.1, §6.3, §8.6. | Python row-by-row loading |
| D10 | **Contracts**: Mapping Spec v1 (§17.2), DRP v1 (§17.3) and the CBM field dictionary v1 become versioned JSON Schemas in `contracts/`, each with an ADR. The TPS (§17.8) is internal: a JSON Schema in `dcs_cbm`, stored in `mapping.tps_version`. | §0.1: contracts are law; the DRP is what Floor 3 reads. | — |
| D11 | **Workbench UI**: React Flow (`@xyflow/react`, MIT) for column-to-field links; CodeMirror 6 (MIT) for the DSL with completions from `POST /v1/dsl/validate`; the live dry-run runs in data-api on a cached 1,000-row sample (target under 3 s). | §9 D-03; both libraries are standard and permissively licensed. | Monaco (heavier) |
| D12 | **Money without FX for now**: `amount_minor` and `currency` always; `amount_base_minor` only when the currency is the organisation's base currency. Other currencies leave it empty, and the DRP says so, until a rate source is chosen (question 3). | §6.3 needs `core.fx_rate`, and nothing feeds it yet. | Pick a free rate API now |
| D13 | **Templates**: a connector mapping template format (YAML in `dcs_cbm/templates/`: match rule on parser plus column set, then a Mapping Spec with placeholders) and three file templates (Tally day book, generic invoice register, generic customer list). A matched template needs no LLM call. | §6.4 step 1 and R7 (cost): templates first. | — |

New ADRs (numbers from 0041): CBM as code and its generator; the Transform DSL and its compiler; the Model Gateway
(adapters, masking, metering, cache, `llm_processing`); local embeddings; deterministic core IDs (changes §6.3's v7);
mapping and transform workflows; Mapping Spec v1; DRP v1; CBM field dictionary v1; templates.
New contracts: `contracts/mapping_spec.v1.json`, `contracts/drp.v1.json`, `contracts/cbm_field_dictionary.v1.json`.

## 2. Control-panel settings this phase adds (ADR-0011)

Fuel lines: auto-accept threshold τ_auto (0.90: `fuel_lines.auto_accept` and `fuel_lines.auto_accept_percent`, P2-T6a2), dry-run sample rows (1,000: `fuel_lines.dry_run_sample_rows`) and pass mark (98 %, for values, rows and totals alike: `fuel_lines.dry_run_pass_percent`, P2-T7a, ADR-0062), sample values
per column sent to the model (20), model per task (classification, field mapping; extends
`fuel_lines.mapping_model`; `mapping_effort` was removed in P2-T3a because GLM 5 has no effort parameter, ADR-0048).
**One model for every region** (the founder, 2026-12-08: the same
processing level everywhere): the panel accepts a model only if it has a local route in every active region (on-demand
in the region, or a geographic profile whose destinations all lie in the region's area; never `global.`), and the
gateway picks that route per tenant region (see question 1). Also: provider routing and a platform-wide LLM switch, price table per model
(for metering; P2-T3a added `fuel_lines.llm_enabled` and `fuel_lines.llm_prices`, ADR-0048), monthly LLM budget per tenant (above it, proposals go to review instead; P2-T3b2 added `fuel_lines.llm_monthly_budget_usd`, ADR-0056), cross-tenant Mapping Memory
on or off (metadata only, §6.4; the tenant opt-out is G-05, later; P2-T8b2: `fuel_lines.mapping_memory` switches it, ADR-0063 §5; P2-T8c: `fuel_lines.mapping_memory_shared_orgs`, how many other organisations must agree before their memories count, 0 for none), response cache lifetime (P2-T3b2 added `fuel_lines.llm_cache_days`), sample values per column in mapping prompts (P2-T3b1 added `fuel_lines.prompt_sample_values`, ADR-0055). Electricals: provider keys
as sealed secrets (for now from the deployment, P2-Q4), Bedrock region per AWS region (deployment-owned). The embedding model is deployment-owned (it is
baked into the image).

## 3. Tasks (each ≤ 1 day)

As in Phase 1, milestone A is a thin vertical slice (members.xlsx → person and membership rows in core, visible in
D-07, with the fake model); B to D widen it. One commit per task, after the full gate; a report at each milestone end.

| ID | Task | Main files | Status |
|---|---|---|---|
| **A — vertical slice** |||||
| P2-T2a | `dcs_cbm` entity framework and generator; first entities: party, person, identifier, address, location, membership; core + core_quarantine migration (tenant schema 0004), field dictionary, TS types, `engine_api_v1` views; codegen check in CI | `packages/py/dcs_cbm/`, `packages/ts/cbm/`, `contracts/` | ✅ 2026-12-08 (ADR-0041, ADR-0042) |
| P2-T5a | `dcs_dsl`: grammar, AST, type checker, DuckDB and Postgres compilers for the core functions (col, lit, cast, trim, title, lower, upper, coalesce, concat, parse_date, parse_amount, to_minor, phone_e164, email_norm, hash_id) | `packages/py/dcs_dsl/` | ✅ 2026-12-08 (ADR-0043) |
| P2-T9a | Tenant schema `mapping` (`mapping_spec`, `tps_version`); Mapping Spec v1 JSON Schema + validator; import-linter contract (D4) | `dcs_cbm/migrations/`, `contracts/`, `dcs_contracts` | ✅ 2026-12-08 (ADR-0044) |
| P2-T9b1 | `dcs_transform`: compile an accepted spec (one DuckDB query per entity), stage in a DuckDB sandbox → Postgres temporary tables (COPY) → quarantine and SCD-2 versions in core, `attributes`, deterministic IDs; tenant migration 0006 (split from P2-T9b) | `packages/py/dcs_transform/` | ✅ 2026-12-08 (ADR-0045, ADR-0046) |
| P2-T9b2 | Transform worker (queue `transform`): `TransformWorkflow` downloads the dataset's Bronze parts with tenant-scoped credentials and runs `dcs_transform`; a Control DB login limited to `tenant_db_role:rw` credentials; panel settings (threads, memory, batch rows, Bronze size cap) | `services/transform_worker/` | ✅ 2026-12-08 (ADR-0047) |
| P2-T3a | Model Gateway: fake and Bedrock adapters, structured output with one repair retry, prompt registry, `llm_call` metering (Control DB migration), `llm_processing` check, panel settings | `packages/py/dcs_model_gateway/`, `control_api/config/catalog.py` | ✅ 2026-12-08 (ADR-0048) |
| P2-T6a1 | Mapping logic: rule classification from the field dictionary, the rule draft, the `map_fields@v1` prompt (metadata only) and reconciling the model's answer with the draft, the Mapping Spec document, its dry run (compile) and the τ_auto decision (split from P2-T6a) | `services/mapping_worker/` | ✅ 2026-12-08 (ADR-0049) |
| P2-T6a2 | `MappingWorkflow` (queue `mapping`): the worker, its Control DB role, τ_auto in the panel, storing the spec version, starting `TransformWorkflow` after an auto-acceptance, and the ingest workflow starting the mapping after profiling (split from P2-T6a). A dataset with a version gets it back; superseding waits for the Workbench's re-map (P2-T13b) | `services/mapping_worker/`, `parse_worker` | ✅ 2026-12-08 (ADR-0050) |
| P2-T13a | data-api `GET /v1/core/{entity}`, `/{entity}/{id}`; page D-07 (entity browse, record detail with `source_refs`) | `services/data_api/`, `apps/web/app/(app)/studio/model/` | ✅ 2026-12-08 (ADR-0051) |
| **B — mapping quality** |||||
| P2-T1a | Full profiling (§6.2): column stats (HLL distinct, top-20, histogram), type inference with format strings (dates, Excel serials, epoch, currency amounts with lakh/crore grouping, percentages) | `control_api/registry.py`, profiler | ✅ 2026-12-08 (ADR-0052) |
| P2-T1b1 | Semantic detectors (email, phone E.164, GSTIN with checksum, PAN, Aadhaar with Verhoeff, IFSC, PIN, URL, IP, UUID, currency code, invoice-no and SKU-like, status/enum, free text) and PII class from values and headers; candidate keys (≤ 3 columns); temporal columns and history span; D-02 shows them (split from P2-T1b) | `control_api/semantics.py`, profiler | ✅ 2026-12-09 (ADR-0053) |
| P2-T1b2 | Inclusion dependencies across a tenant's datasets (FK candidates with a containment score), kept per tenant and refreshed when a dataset is profiled; D-02 lists them (split from P2-T1b) | `control_api/inclusion.py`, tenant migration 0007 | ✅ 2026-12-09 (ADR-0054) |
| P2-T3b1 | Masking (D6): sample values reach a prompt only through the gateway, as tokens keyed per tenant (`Vault.derive`), none from sensitive columns; the scanner on every prompt; `map_fields@v2` with semantic types, PII classes and up to 20 masked values per column (panel `fuel_lines.prompt_sample_values`) (split from P2-T3b) | `dcs_model_gateway/masking.py`, `mapping_worker/` | ✅ 2026-12-09 (ADR-0055) |
| P2-T3b2 | OpenAI-compatible adapter; response cache (`llm_response`, Control migration 0009); per-tenant monthly budget cap (panel `fuel_lines.llm_monthly_budget_usd`, `fuel_lines.llm_cache_days`) (split from P2-T3b) | `dcs_model_gateway/`, `control_api/llm.py` | ✅ 2026-12-09 (ADR-0056) |
| P2-T4a | Classification benchmark: an entity label for every corpus table, profile snapshots per file, top-1 and confident-wrong floors; the rule fixes it showed (parent switch only for a dimension that belongs to its parent, headers under a group) (split from P2-T4) | `tests/mapping_benchmark/`, `fixtures/corpus/labels.json` | ✅ 2026-12-09 (ADR-0059) |
| P2-T4b | Classification: a local embedding model's similarity between the dataset (name, headers) and each CBM entity, as a second signal among the entities the rules find close; timestamps as evidence (ADR-0060: onnxruntime instead of fastembed, vectors in memory until P2-T8) (split from P2-T4) | `mapping_worker/classify.py`, `similarity.py`, `embeddings.py` | ✅ |
| P2-T4c | Classification: LLM tie-break between close entities; confidence calibrated on the corpus benchmark (must land before milestone B closes: ADR-0059) (split from P2-T4). ADR-0061: `map_fields@v3` (candidates best first, the file, "none"); one recorded GLM 5 run ($0.57); four calibration tables, fitted per shape and shipped as `calibration.json`; the mapping step replayed with floors | `mapping_worker/classify.py`, `calibration.py`, `prompting.py` | ✅ |
| P2-T4d | The dataset's file name as a classification hint (a CSV's table is `data`), read from the stream's `source_locator` in the tenant registry (the archive member's last part, else the upload); no top-1 change after P2-T4b, three more right targets at τ_auto (correction in ADR-0059) (split from P2-T4) | `mapping_worker/store.py`, `classify.py` | ✅ |
| P2-T7a | Dry-run engine: the dataset's first 1,000 Bronze rows, the compiled queries over them without writing, per-field parse counts and amount totals, four assertions (values parse ≥ 98 %, keys unique, rows load, totals reconcile, with the total row found at the table's ends), a value-free summary and an on-demand before/after preview; panel `fuel_lines.dry_run_sample_rows`, `fuel_lines.dry_run_pass_percent` (split from P2-T7) | `dcs_transform/dry_run.py` | ✅ (ADR-0062) |
| P2-T7b | The dry run in the mapping flow: new versions are stored as drafts (`auto_acceptable` keeps the decision, tenant schema 0009); the transform worker dry-runs them on its own queue `dry-run` and keeps the summary in the version's `dry_run`; `mapping.decide_version` accepts only what passed (D8) (split from P2-T7) | `transform_worker/`, `mapping_worker/` | ✅ (ADR-0062) |
| P2-T8a | Review items (`raw_registry.review_item`): `mapping.decide_version` opens one for every draft that stays a draft (reasons, failed checks; also after a dry run that could not run), `map_dataset` one for an unmapped dataset; deterministic IDs, no values; data-api `GET /v1/reviews`, `GET /v1/reviews/{id}` (split from P2-T8) | `mapping_worker/store.py`, data-api `routers/reviews.py` | ✅ (ADR-0063) |
| P2-T8b1 | Human decisions: control-api `POST /v1/mappings/{spec_id}/decision` (`mapping:approve`) runs `MappingDecisionWorkflow` on queue `mapping` and waits for it: accept a draft or an auto-accepted version, reject a draft; provenance `reviewed_by`, the review item resolved, audited; an accepted version loaded (split from P2-T8) | `control_api/mappings.py`, `mapping_worker/` | ✅ (ADR-0063 §4) |
| P2-T8b2 | Mapping Memory: each field of an accepted version as `(column name, stats signature, semantic type) → CBM field`, embedded by the local model, in the Control DB (pgvector, metadata only, keyed by organisation); panel `fuel_lines.mapping_memory` (split from P2-T8). Single-column fields of versions a person accepted only; `mapping.remember` after the load starts, its failure only logged; Control migration 0011, pgvector created by `bootstrap` | `control_api/memory.py`, migration 0011, `mapping_worker/memory.py` | ✅ (ADR-0063 §5) |
| P2-T8c | Mapping Memory read back: the nearest accepted fields as one more signal for classification and field proposals (split from P2-T8). Near-identical headers only (cosine ≥ 0.9), read as name scores; other organisations' through `mapping_memory_shared` (Control migration 0012: fields and counts only, at least `fuel_lines.mapping_memory_shared_orgs` organisations, never fewer than two); few-shot examples in the prompt left to P2-Q6 | `mapping_worker/classify.py`, `memory.py`, `control_api/memory.py` | ✅ (ADR-0063 §5) |
| P2-T2b1 | The remaining CBM v1 entities: all 11 domains of §6.3, 65 new entities (tenant schema 0008, CBM 0.7); `employee` refused by the loader until P2-T9c; children of a classification claim their columns (split from P2-T2b, done before P2-T4: its calibration needs them) | `dcs_cbm/entities/` | ✅ 2026-12-09 (ADR-0057) |
| P2-T2b2 | Loading fact entities in `dcs_transform` (refused until then, ADR-0046): one row per source record, updated in place unless a newer batch wrote it; D12 base amounts where the currency is the org's base currency, read by the transform role (Control migration 0010); facts with a required timestamp wait for `parse_datetime` (P2-T5b) (split from P2-T2b) | `dcs_transform/` | ✅ 2026-12-09 (ADR-0058) |
| **C — pipeline** |||||
| P2-T5b1 | DSL value functions: `parse_datetime` (21 fixed zones), `excel_serial_to_date`, `date_trunc`, `regex_match`, `regex_extract`, `regex_replace` (a regex subset both engines read alike, bound as a canonical parameter), `split_part`, `nullif`, `map_values` (with `{...}` maps), `gstin_norm`, `if_`, `is_null`, `sum_cols`; tenant schema 0010 with their helpers; property tests (generated typed expressions run over awkward rows and give the same values in both engines; damaged ones refused with position and message); ≥ 95 % branch coverage (split from P2-T5b) | `dcs_dsl/`, tenant migration 0010 | ✅ (ADR-0064) |
| P2-T5b2 | The row-level parts of §6.4: `unpivot` and `lookup(dataset, key_column, key, value_column)` over a tenant dataset in the same DuckDB; they change the Mapping Spec, so a contract version, an ADR and its version bump. Row filters are in the Mapping Spec already (`row_filters`) and can be written with P2-T5b1's functions; `ref` was built in P2-T9b1 (ADR-0046) (split from P2-T5b) | `contracts/`, `dcs_transform/`, `dcs_dsl/` | ✅ 2026-12-10 (ADR-0065: Mapping Spec v2) |
| P2-T6b1 | Proposer: timestamp fields through `parse_datetime` in the organisation's time zone (a date at midnight; UTC and a review where the country has several zones); row filters for subtotal rows (a text column whose most frequent values hold a total's label); a child (`also_creates`) whose required field no column fills is left out, so the target still loads. *Moved from milestone B (2026-12-09)* (split from P2-T6b) | `mapping_worker/classify.py`, `rules.py` | ✅ 2026-12-10 (ADR-0066) |
| P2-T6b2 | Proposer: unpivot of wide period columns (a column per month becomes a row per month, Mapping Spec v2); the proposer reads the dataset as the unpivot makes it (split from P2-T6b) | `mapping_worker/wide.py` | ✅ 2026-12-10 (ADR-0066 §5) |
| P2-T10 | Template format + matcher; templates: Tally day book (→ invoice, payment), generic invoice register, generic customer list. *Built (ADR-0067): the day book's vouchers become journal entries and their ledger entries journal lines, as the corpus labels them; a dataset has one live spec, so invoices and payments by voucher type are P2-Q9* | `dcs_cbm/templates/` | ✅ 2026-12-10 (ADR-0067) |
| P2-T11 | TPS v1 (schema, semver + content hash, a new version per change), `ReplayWorkflow` from Bronze, restore an older version; determinism test (byte-identical core). *Built (ADR-0068): the route that starts a replay comes with the Workbench's version history (P2-T13b)* | `dcs_transform/replay.py` | ✅ 2026-12-10 (ADR-0068) |
| P2-T9c | The loader encrypts secret identifiers per field with keys derived from the tenant key (`dcs_vault`) and pseudonymises employee names and IDs (keyed HMAC, `core.pii_vault`) (§8.6, D9). *Built (ADR-0069): the IDs of a pseudonymous entity are keyed too, and a secret field's column may not be read into another field* | `dcs_transform/`, tenant migration 0011 | ✅ 2026-12-11 (ADR-0069) |
| P2-T12 | DRP v1 generator (presence, rows, parties, history span and gaps, completeness of commonly needed fields, sources, basic business signals) + `contracts/drp.v1.json`; `drp.snapshot`; `GET /v1/drp`. *Built (ADR-0070): every CBM entity listed; READY, PARTIAL and MISSING are DRP v1 rules; a snapshot is kept only when what it says changed* | `dcs_transform/drp.py`, `contracts/`, tenant migration 0012 | ✅ 2026-12-11 (ADR-0070) |
| **D — pages, benchmark, gate** |||||
| P2-T13b1 | Workbench reads (split from P2-T13b): data-api `GET /v1/mappings` (versions by status and dataset, with a cursor), `GET /v1/mappings/{dataset_id}` (columns, versions, the live one, one in full with its dry run), `POST /v1/dsl/validate` (an expression typed by `dcs_dsl.check` against the dataset's columns, its unpivot, its lookups and its field; completions at the cursor from `dcs_dsl.catalog`) | `services/data_api/`, `dcs_dsl/catalog.py` | ✅ 2026-12-11 (ADR-0071) |
| P2-T13b2a | Workbench edits (split from P2-T13b2): control-api `PUT /v1/mappings/{dataset_id}` runs `MappingEditWorkflow` (a person's edit, compiled for the dataset, becomes the next version, a draft, then dry-run and decided by `MappingCheckWorkflow`; a stale base version is a conflict); accepting a version replaces the dataset's live one, and core is rebuilt from its batch by `ReplayWorkflow` | `services/control_api/`, `services/mapping_worker/` | ✅ 2026-12-11 (ADR-0072) |
| P2-T13b2b | Live dry run: `POST /v1/mappings/{dataset_id}/dry-run` of an unsaved spec on queue `dry-run` (under 3 s for 1,000 rows); its before/after preview kept in the tenant DB for a short time and read from data-api, never through a workflow (ADR-0062) | `services/control_api/`, `services/transform_worker/`, `services/data_api/` | ⬜ |
| P2-T13b2c | TPS routes: data-api `GET /v1/tps` (versions), control-api `POST /v1/tps/replay` and restore (ADR-0068) | `services/control_api/`, `services/data_api/` | ⬜ |
| P2-T13b3 | D-03 Mapping Workbench page: columns, React Flow links, CBM fields, confidence chips, DSL editor with completions, live dry-run preview, accept / edit / reject, version history with restore and replay | `apps/web/app/(app)/studio/mapping/` | ⬜ |
| P2-T13c | D-04 review queue (bulk actions), D-09 readiness (basic) | `apps/web/app/(app)/studio/` | ⬜ |
| P2-T13d | Admin: M-07 CBM and templates (versions, field dictionary, Mapping Memory stats), M-08 concierge queue (mapping escalations and the P1 unsupported-format cases), M-11 Model Gateway (providers, routing, prompt versions, cost and errors by tenant and task) | `apps/admin/` | ⬜ |
| P2-T14 | Mapping accuracy benchmark: ground-truth labels (entity, field per column) for the corpus + "trap" datasets with look-alike columns; targets: classification top-1 ≥ 90 %, field F1 ≥ 0.85 before review, 0 wrong auto-accepts on traps; one real-model run (budget, question 2) and recorded responses for CI | `tests/mapping_benchmark/`, `fixtures/corpus/` | ⬜ |
| P2-T15 | Privacy and prompt-injection suites: no raw PII in any logged prompt; cells with instructions change nothing beyond the schema; the DSL never executes code | `tests/security/` | ⬜ |
| P2-T16 | E2E (customer xlsx → auto-mapped → one field to review → owner accepts in D-03 → rows in D-07), demo script, ADRs, PROGRESS, gate report (median LLM cost and latency per dataset) | `tests/e2e/`, `docs/` | ⬜ |

## 4. Tests required (from §13 Phase 2)
- Unit: DSL grammar and type checker (property tests: generated valid ASTs compile; invalid ones rejected with precise
  errors); amount and date parsers (Indian grouping, `Cr`/`Dr`, parenthesised negatives)
- Mapping accuracy benchmark on the corpus with labelled ground truth: classification top-1 ≥ 90 %; field mapping
  F1 ≥ 0.85 before review; 0 incorrect auto-accepts on the trap datasets
- Privacy: no raw PII value in any prompt payload (scanner over every logged prompt)
- Prompt injection: instructions in cells change nothing beyond the schema; the DSL never executes code
- Determinism: same TPS version + same Bronze → byte-identical core rows (hash compare)
- Replay: change a mapping → replay → core updated; the old version can be restored
- Isolation: every new data-api route classified and attacked with tenant B's IDs
- E2E: upload a customer xlsx → auto-mapped → one field needs review → owner accepts in the Workbench → rows in D-07

## 5. Acceptance criteria
- [ ] Every corpus dataset reaches `ACCEPTED` (auto or after scripted review) and loads into core without errors
- [ ] No LLM is involved in executing transforms (import-linter rule: the compile and execute path has no Model Gateway
      dependency)
- [ ] The Workbench supports accept, edit and reject, DSL autocomplete, and a live dry-run in under 3 s for 1,000 rows
- [ ] DRP v1 is generated and validates against its schema
- [ ] LLM cost per dataset is logged; median cost and latency are reported in the gate report
- [ ] Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011)

**Demo:** continue "Northwind Fitness": members.xlsx → party + person + membership; Tally day book → invoice + payment
through the template; review of the ambiguous "Amt" column; the core rows and the DRP.

## 6. Risks and questions for the founder
1. **Model (F2, decided by the founder 2026-12-08): GLM 5 (`zai.glm-5`) on Bedrock, the same in every region; it
   runs on AWS credits and needs no form or Marketplace subscription.**
   - Why not Claude: Haiku 5.5 has no India-only route; Sonnet 5 (the only model local in all four regions) was refused
     on a test call ("not available for this account"; the account is billed by AWS India), and every Claude model
     needs Anthropic's use-case form. The founder chose not to depend on that.
   - Candidates, all on-demand inside Mumbai, London and N. Virginia (data stays in the region), billed as plain
     Amazon Bedrock usage (no Marketplace, no use-case form), each answered a test call in all three regions:
     **GLM 5** (`zai.glm-5`, default until the benchmark), Kimi K2.5, DeepSeek V3.2, MiniMax M2.5. Cost per 1,000 new
     tables (Mumbai, 2 calls of ~6k in / 1k out): GLM 5 $22, Kimi K2.5 $16, DeepSeek V3.2 $13, MiniMax M2.5 $7.
   - The benchmark (P2-T14) may switch to a cheaper candidate only if it meets the same targets; the panel holds one
     model for all regions.
   - **Singapore is left out for now** (planned, not active): none of the candidates is local there. Activating a
     region will be refused while the mapping model has no local route in it (or the founder revisits the choice).
   - Effect on D3: the Bedrock adapter uses the Converse API (boto3 `bedrock-runtime`), not the Anthropic SDK. These
     models have no guaranteed JSON mode, so the gateway's validation and one repair retry carry the load; a second
     invalid answer goes to review. Dev and CI keep the fake provider.
2. **Benchmark spend:** one comparison run of the four candidates ($8.77), then prompt tuning on a 30-table subset
   (about 20 runs, at most $13.24 on GLM 5) and 3 full runs (at most $9.93): $31.94: **cap $70 for the phase
   (set by the founder 2026-12-08)**, leaving room for extra prompt iterations, enforced by the per-tenant LLM budget setting on the benchmark tenant.
3. **FX rates:** `amount_base_minor` needs a rate source (RBI reference rates, ECB, or a paid feed). Until decided,
   only base-currency amounts are converted (D12).
4. **CBM field lists:** §6.3 gives key fields only. I will write full v1 field lists (in the ADR and visible in M-07);
   after Phase 3 the engine team depends on them, so later changes must be additive (§6.3 governance). Review wanted
   before milestone B ends.
5. **D7 changes the SPEC** (UUIDv5 instead of v7 for core IDs) to make replays byte-identical. Approve?
   - Approved with the plan. Built as UUIDv8 over SHA-256 instead of v5 (ADR-0045), for the reason in D7.
6. **Size:** the SPEC estimates this phase among the largest. I will build milestone by milestone (A → D) with a report
   at each end, as in Phase 1.
