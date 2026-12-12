# Phase 2 Gate — Floor 2a: Profiling, CBM, LLM Mapping, Transform
Date: 2026-12-12 | Commits: 032d77e (P2-T2a) to 4bc6eba (P2-T16) | Tag: v0.2.0 | Reviewer: founder

Plan: `docs/phases/PHASE_2_PLAN.md` (approved 2026-12-08: GLM 5 on Bedrock, the same model in every region; benchmark
cap $70). Decisions: ADR-0041 to ADR-0081. Environment: the dev stack on the build server (Oracle ARM64, 2 cores,
12 GB; Docker is off on the PC); CI on GitHub's x86 runners. The mapping model in dev and CI is the fake provider,
which echoes the rule draft. The benchmark and the acceptance test replay one recorded GLM 5 run
(`map_fields@v4`, 2026-12-11; the earlier `map_fields@v3` run of 2026-12-09 is kept for comparison).

## Acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | Every corpus dataset reaches `ACCEPTED` (auto or after scripted review) and loads into core without errors | ⚠️ 95 of 99; 4 wait (P2-Q10) | `tests/mapping_benchmark/test_acceptance.py` (ADR-0081) maps each of the 99 corpus tables that name a CBM entity as the worker does, then dry-runs the version: the compiled spec's own queries over the table's Bronze, with its four assertions (values parse, keys unique, rows load, totals reconcile). With v4's answers, on the build server (mdbtools installed, as in CI): **4** are accepted without review, **37** as proposed, and **54** after the scripted review in `review.json` (45 entries, each saying why). Of the 3 Access tables, Parties is accepted without review (as `party`, its label), Bills after review, and BillItems waits; where mdbtools is missing they are skipped (3, 37, 53). **4 wait**: three name their parent only in another dataset (entity resolution, Phase 7), and one has no date where a bill, an expense and a payment each need one. The 67 tables with no CBM entity (metadata, set-aside rows, the chaos files) are rejected by a person and counted apart. Loading the corpus found two defects, both fixed in P2-T16: a blank amount next to its currency counted as an unreadable amount, and the Tally ledger template quarantined every line (`tally_ledger_entries@2`) |
| 2 | No LLM is involved in executing transforms (import-linter: the compile and execute path has no Model Gateway dependency) | ✅ | `lint-imports` in `make lint` and CI's python-quality job: "No LLM on the transform or data path (D4)" forbids the gateway and the `anthropic` and `openai` SDKs in `dcs_dsl`, `dcs_transform`, the transform worker and data-api, and "Only the mapping worker uses the Model Gateway (D3)" keeps the gateway out of every other package. Bedrock is reached through boto3 and an OpenAI-compatible endpoint through httpx, which the import graph cannot see, so `tests/security/test_llm_boundary.py` looks for Bedrock's runtime client and the Chat Completions path in the same packages' source. The model's output is a Mapping Spec only: `test_an_expression_outside_the_dsl_never_reaches_the_spec`, `test_literals_and_column_names_cannot_break_out_of_the_sql` (ADR-0044, ADR-0079) |
| 3 | The Workbench supports accept, edit and reject, DSL autocomplete, and a live dry run in under 3 s for 1,000 rows | ✅ | D-03 `/studio/mapping` (P2-T13b3): accept and reject (`POST /v1/mappings/{spec_id}/decision`, ADR-0063), an edit saved as the next draft (`PUT /v1/mappings/{dataset_id}`, ADR-0072), a CodeMirror editor typed by `POST /v1/dsl/validate` with completions from `dcs_dsl.catalog` (ADR-0071), and the live dry run of the unsaved spec (`POST /v1/mappings/{dataset_id}/dry-run`, ADR-0073). **From the click to the answer on the page, 1,000 rows: median 1.29 s** over five runs (1.22 to 1.86 s), `tests/perf/specs/mapping.perf.spec.ts` on the build server's stack (the page's server action, control-api, the transform worker's `dry-run` queue and back, the preview from data-api). The dry run itself, `transform_worker` `test_a_live_dry_run_of_a_thousand_rows_answers_in_seconds`: 0.50 s. The E2E accepts in D-03; the demo edits, dry-runs (2.2 s from the click) and saves |
| 4 | DRP v1 is generated and validates against its schema | ✅ | `contracts/drp.v1.json` (ADR-0070), built from core after every load and replay and checked against the contract before it is kept (`drp.snapshot`). `dcs_contracts` `test_drp.py` (the contract, what it refuses), `dcs_transform` `test_a_document_of_this_shape_passes_its_contract`, `test_the_drp_says_what_core_holds` (integration), `test_drp_snapshots_are_append_only`; data-api `GET /v1/drp`; D-09 in the demo |
| 5 | LLM cost per dataset is logged; median cost and latency are reported in the gate report | ✅ | Every gateway call writes an `llm_call` meter row with its organisation, dataset, task, prompt version, model, region, tokens, cost and latency (ADR-0048, ADR-0056); M-11 sums them by Postgres (ADR-0076). GLM 5's recorded run with the shipped prompt (`map_fields@v4`, 2026-12-11) over the corpus and the traps: 134 shapes, 117 answered, 16 had no rule draft to send, 1 was withheld by the prompt scanner. **Per answered table: median $0.0060 (p90 $0.0085, max $0.0114) and median 1.80 s (p90 3.80 s, max 13.2 s)**; median 4,124 tokens in and 186 out; $0.7247 in all; ap-south-1 and eu-west-2, no retries. The v3 run (124 shapes, 107 answered): median $0.0052 and 1.90 s, $0.568 in all |
| 6 | Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011) | ✅ | 16 Fuel lines settings (`config/catalog.py`): LLM processing on or off, the mapping model, its prices, auto-accept and τ_auto, dry-run rows and pass share, Mapping Memory and the organisations needed to share it, the monthly LLM budget, cache days, sample values in a prompt, and the transform's threads, memory, batch rows and Bronze size. The model provider, its OpenAI-compatible endpoint, regions, key and whether DCS runs it are the deployment's, listed read-only in Electricals since P2-T16 (29 values in all) |

## Tests required by §13 P2

| Test | Where | Result |
|---|---|---|
| DSL grammar and type checker: generated valid ASTs compile, invalid ones are refused with precise errors | `dcs_dsl` `test_properties.py` (Hypothesis over generated expressions; DuckDB and Postgres give the same values), `test_checker.py` | ✅ |
| Amount and date parsers (Indian grouping, `Cr`/`Dr`, parenthesised negatives) | `dcs_dsl/examples.py`, run by both engines (`1,00,000.50`, `500 Cr`, `(500)`, 21 zones, Excel serials) | ✅ |
| Mapping accuracy on the corpus: classification top-1 ≥ 90 % | `tests/mapping_benchmark` (ADR-0059, ADR-0080), the replayed step on v4's answers | ❌ 63 of 77 labelled shapes (82 %), as with v3 |
| Field mapping F1 ≥ 0.85 before review | same, over the 462 labelled columns | ❌ 0.775 (precision 0.850, recall 0.712; v3's answers through the same code: 0.748) |
| 0 incorrect auto-accepts on the trap datasets | same, ten look-alike traps in `f_lookalikes` | ✅ 6 shapes accepted without review, all right; none wrong |
| Privacy: no raw PII value in any prompt payload | `tests/security/test_mapping_model.py` (ADR-0079): every corpus table through the worker's prompt path, checked against every personal value in the corpus, in prompts, log lines and meter rows; `test_every_prompt_sent_passes_the_scanner` | ✅ |
| Prompt injection: instructions in cells change nothing beyond the schema; the DSL never executes code | same file: `test_cells_cannot_change_the_instructions`, `test_an_answer_outside_the_schema_is_refused`, `test_an_entity_or_field_outside_the_cbm_falls_back_to_the_rules`, `test_an_expression_outside_the_dsl_never_reaches_the_spec`, `test_the_dsl_names_its_own_functions_only`, `test_literals_and_column_names_cannot_break_out_of_the_sql` | ✅ |
| Determinism: same TPS version + same Bronze → byte-identical core rows | `dcs_transform` `test_a_replay_rebuilds_the_same_core` (a digest of every core row, before and after two replays), `test_ids.py` (golden UUIDv8 IDs, ADR-0045) | ✅ |
| Replay: change a mapping → replay → core updated; the old version can be restored | `test_a_changed_mapping_is_replayed_and_the_old_one_restored`, `test_a_restore_makes_the_older_mappings_live_again`, control-api `test_pipeline.py` | ✅ |
| Isolation: every new data-api route classified and attacked with tenant B's IDs | `tests/isolation`: data-api's `/v1/core`, `/v1/reviews`, `/v1/drp`, `/v1/mappings`, `/v1/dsl/validate`, the dry-run preview and `/v1/tps`; control-api's decision, edit, trial, help and replay routes, and the staff routes M-07, M-08 and M-11 | ✅ 231 passed (Phase 1: 163) |
| E2E: upload a customer xlsx → auto-mapped → one field needs review → owner accepts in the Workbench → rows in D-07 | `tests/e2e/specs/phase2.spec.ts`: a new customer keeps its books in rupees and uploads the corpus's returns as a sheet; D-04 lists the draft, D-03 shows `requested_at` at 80 % and every other field at 100 %, the owner accepts, and D-07 counts 30 returns, one of which shows the file's reason and refund, its source key and the columns no field holds | ✅ 5 passed in 37 s (build server's stack); CI run 48936117112 |

## Test summary

Final run on the build server, 2026-12-11 on the P2-T16 tree (fast gate = CI's lint, type-check, unit and web jobs;
integration = CI's python-integration job):

unit: services 1954 ✓ (integration tests deselected) · libraries 2221 ✓ (authz 477, vault 57, contracts 140, cbm 84,
dsl 849, model gateway 150 at 99.9 to 100 % coverage; transform 64 at 99.2 %; common 102 at 97.6 %; mapping worker
298 at 96.5 %; floors 90 to 95 %) · web 208 ✓ · admin 50 ✓ · ui 11 ✓ · api-client 4 ✓ · cbm 4 ✓
corpus: 141 ✓ (the parsed corpus against its snapshots, manifest checks, header detection, generator rebuild)
mapping benchmark: 124 ✓ (classification, field F1 and the replayed step on `map_fields@v4`'s answers, the
look-alike traps, calibration up to date, and the acceptance of every corpus table: 4 / 37 / 54 / 4 waiting)
security: 96 ✓ (Phase 1's archive and parser attacks, plus the LLM boundary, privacy and prompt-injection suites)
integration (testcontainers Postgres, RustFS, Temporal test server, the sandbox images): control-api 434 ✓ ·
data-api 118 ✓ · realtime-gw 12 ✓ · parse-sandbox 44 ✓ · parse-worker 1190 ✓ · restore-runner 88 ✓ · mail-in 29 ✓ ·
sftp-gateway 42 ✓ · transform-worker 34 ✓ · mapping-worker 329 ✓ · parse-docs 88 ✓ (2408 in all) · service coverage
94 % (floor 80 %) · `dcs_dsl` on Postgres 438 ✓ · `dcs_transform` 82 ✓
isolation: 231 ✓ (every new control-api and data-api route classified and attacked with another tenant's IDs)
e2e (build server's stack): Phase 2 journey 5 ✓ (37 s) · demo script 1 ✓ (1.1 min) · perf 3 ✓ (P2-T16, the live dry
run: median 1.29 s)
static: ruff clean; import-linter's contracts kept; `mypy --strict` clean (324 files); `tsc --noEmit` and eslint
clean in web and admin; `dcs_cbm.codegen --check` clean (the generated migrations, views, dictionary and types match
the entities)
CI on GitHub: run 48936117112 on 4bc6eba (all of Phase 2) green in all 8 jobs: security, python-quality,
python-unit, python-integration, web, keycloak-theme, images, and e2e-smoke (every journey, Phase 0 to 2, on a fresh
stack with the heavy profile). On the first attempt e2e-smoke stopped in its install step (`pnpm install` and
Playwright's browser, 21 s, before any test); the founder re-ran it unchanged and it passed (attempt 2)

## Demo script result

Run on the build server's stack with `pnpm --filter @dcs/e2e demo` (`tests/e2e/demo/phase2.demo.ts`), 1 passed in
1.1 min. "Northwind Fitness" signs up, keeps its books in rupees, accepts the DPA and uploads the members workbook
(three branch sheets), the FY2024-25 Tally day book and the payments sheet. Screenshots in `docs/phases/assets/P2/`:

| # | Screenshot | What it shows |
|---|---|---|
| 1 | `01-review-queue.png` | D-04: 6 items. The three branches, the payments and the day book's ledger entries are drafts "not confident enough to accept on its own"; the workbook's cells outside the tables are a draft whose dry run fails (values do not parse), for a person to reject |
| 2 | `02-members-workbench.png` | D-03, Koramangala: person + membership. `full_name` and the membership's `person_id` at 100 %, code, email, phone, plan and member code at 90 %; the dates of birth, written two ways, left unlinked (known issue) |
| 3 | `03-tally-vouchers-template.png` | The day book's vouchers: "proposed by template tally_vouchers; this is the live version", accepted without review at 95 % and loaded, with no model call |
| 4 | `04-amt-unlinked.png` | Payments: receipt number, method and date linked; the ambiguous "Amt" column linked to nothing |
| 5 | `05-amt-linked-dry-run.png` | The owner gives "Amt" the payment's amount (`to_minor(parse_amount(col("Amt"), "en_IN"), "INR")`) and dry-runs: "over the first 60 rows: it passes", 1.6 s from the click, with the rows before and after. Saved as version 2 and accepted |
| 6 | `06-core-entities.png` | D-07: Person 96, Membership 96, Payment 60, Journal entry 30, Journal line 60 |
| 7 | `07-person-record.png` | A person: the fields, their source records and the columns kept beside them |
| 8 | `08-readiness.png` | D-09: 1 of 11 domains ready, pipeline version 1.5.0; revenue from subscriptions and transactions, read from the business model |

The plan's demo asks for "members.xlsx → party + person + membership" and "Tally day book → invoice + payment through
the template". The members map to person + membership, with no party: `person.party_id` (the account a person belongs to) is optional, and the rules create none for an individual member.
The day book maps to journal entries and their lines (P2-Q9): a dataset has one live spec, so one voucher stream
cannot become invoices for its Sales vouchers and payments for its Receipts.

## Contracts changed
Four new contracts, no existing one changed (no version bump): CBM Field Dictionary v1
(`contracts/cbm_field_dictionary.v1.json`, ADR-0042), Mapping Spec v1 and v2 (`contracts/mapping_spec.v1.json`,
ADR-0044; `mapping_spec.v2.json`, ADR-0065: `unpivot` and `lookups`) and Data Readiness Profile v1
(`contracts/drp.v1.json`, ADR-0070). The Tenant Pipeline Spec 1.0 is pinned by its JSON Schema in `dcs_cbm`
(ADR-0068). OpenAPI grows: control-api mapping decisions, edits, live dry runs, help requests, replay, the Model
Gateway, CBM and concierge consoles; data-api core, reviews, mappings, DSL validation, dry-run previews, TPS and DRP.

## Known issues / deferred

| Item | Detail |
|---|---|
| Two P2-T14 targets not met | Top-1 82 % against 90 % and field F1 0.775 against 0.85, with `map_fields@v4`'s recorded answers (P2-T14b, $0.72; v3's gave 82 % and 0.748 through the same code). The gap is what neither the rules nor the model sees: 14 shapes whose target both the classifier and the model miss, columns of formats no rule reads, and personal columns, whose values the model sees only as tokens |
| 4 corpus tables wait (P2-Q10) | Three need references across datasets (Phase 7); one needs a date from the customer. Listed in `review.json` with `waits`, so the test fails when one starts to load |
| Distinct counts on small tables are estimates | The profiler's key search uses `approx_count_distinct`; on a 30-row table it read 30 distinct GUIDs as 28, so the Tally template's key check failed for the FY2023-24 day book, which goes through the rules instead. Counting exactly below some row count changes stored profiles and their snapshots: the next profiler change |
| A date column written two ways has no profiled format | The members workbook writes dates of birth day first and as ISO dates, so the rules leave the column out, and the model, which sees a date of birth as `9999-99-99`, reads one way (v4) or both (v3). The review reads both; a profile that records each format a column uses goes with the next profiler change |
| A Shopify export repeats a SKU in one order | Nothing tells the two lines apart; the review expects 2 rows quarantined as `duplicate_key` |
| `invoice_register` keeps a status as written | "Sent" and "Part paid" are not CBM statuses; the review maps them. A template version with a value map goes with the next template release |
| The web app shows times in UTC | No page passes the organisation's time zone (the business profile's) to `formatDateTime`, so a request dated 20/12/2025, read as midnight in India, shows in D-07 as 19 Dec 2025, 18:30. The stored value is right. Every page that shows a time needs the tenant's locale: one change across the app, with the next UI task |
| Open questions still "proposed" | P2-Q1 (FX rates), P2-Q2 (CBM field lists), P2-Q4 (provider keys), P2-Q5 (τ_auto without a model answer), P2-Q6 (memory as few-shot examples), P2-Q7 (DSL weight limit), P2-Q8 (pinned lookups), P2-Q9 (invoices and payments from Tally vouchers), P2-Q10 (the 4 waiting tables). Each runs on its documented interim answer |
| Dev stack: Object-Locked test data | 195 object versions on the build server's stack (Phases 1 and 2: perf, E2E and demo customers) stay locked until 2027-01-10 at the latest (30-day compliance lock); the S3 volume holds 8.0 GB. `make reset` cannot remove them before then |

## Go / No-Go: ☒ GO ☐ NO-GO   — signed: founder (BHASKAR2411), 2026-12-12 ("close phase 2", given in the build chat after green CI: run 48936117112 on 4bc6eba; recorded by the builder)

Builder's assessment: five of the six acceptance criteria are met with test evidence; the first is met for 95 of the
99 corpus tables that name a CBM entity, and the 4 others wait for Phase 7's references or a date from the customer
(P2-Q10). Every test §13 asks for exists and passes on the build server and in CI, except two accuracy targets that
are measured and not met: classification top-1 82 % against 90 %, and field F1 0.775 against 0.85 (P2-T14). Nothing
was accepted wrongly without review, on the corpus or on the traps. Loading the corpus found two defects (a blank
amount beside its currency, the Tally ledger template's other side), both fixed with tests in P2-T16.

At GO: the CI run is green (above). The 4 waiting tables, the two accuracy targets and the nine proposed questions
(P2-Q1, Q2, Q4 to Q10) carry over as open items (`docs/OPEN_QUESTIONS.md`).
