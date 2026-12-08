# Build Progress

| Phase | Status | Started | Gate passed | Tag | Notes |
|---|---|---|---|---|---|
| P0 Foundations | ✅ passed | 2026-11-06 | 2026-11-11 | v0.0.0 | GO signed by the founder; evidence in `docs/phases/PHASE_0_GATE.md` |
| P0.5 Control Panel (founder-inserted, ADR-0011/0012) | ✅ passed | 2026-11-11 | 2026-12-03 | v0.0.5 | GO signed by the founder; evidence in `docs/phases/PHASE_0_5_GATE.md` |
| P1 Floor 1a: Files & Raw Zone | ✅ passed | 2026-12-03 | 2026-12-08 | v0.1.0 | Plan approved 2026-12-03: `docs/phases/PHASE_1_PLAN.md`. Milestone A (vertical slice: upload → datasets with locators and profiles) done 2026-12-04. Milestone B (all format families, P1-T4c to P1-T5b) done 2026-12-06. Milestone C (other entry points and the remaining P1 pages): P1-T9a e-mail-in done 2026-12-06; P1-T9b SFTP drop done 2026-12-06; P1-T12b1 onboarding (business profile contract, consent) done 2026-12-06; P1-T12b2 sources, runs, pause and retry done 2026-12-06; P1-T12c parser switches, OCR languages and M-03 sources done 2026-12-07. Milestone D (corpus, security, performance, gate): P1-T13a Messy Data Corpus v1 done 2026-12-07; P1-T13b binary fixtures part 1 done 2026-12-07 (`.bak` and `.pst` remain); P1-T14 security tests done 2026-12-07; P1-T15 performance and resilience done 2026-12-07; P1-T16 E2E, demo script and gate report done 2026-12-07. GO signed by the founder 2026-12-08 after green CI (run 47912163349); evidence in `docs/phases/PHASE_1_GATE.md` |
| P2 Floor 2a: Profiling, CBM, LLM Mapping, Transform | 🟨 in progress | 2026-12-08 | | | Plan approved 2026-12-08: `docs/phases/PHASE_2_PLAN.md` (mapping model GLM 5 on Bedrock, the same in every region; benchmark cap $70). Milestone A (vertical slice: members.xlsx → core rows in D-07 with the fake model) started; P2-T2a CBM as code (framework, generator, first six entities, tenant schema 0004, field dictionary contract, `@dcs/cbm`) done 2026-12-08; P2-T5a Transform DSL (grammar, type checker, DuckDB and Postgres compilers for the core functions, one example table run in both engines) done 2026-12-08; P2-T9a mapping schema (Mapping Spec v1 contract and validator, tenant schema 0005 with spec versions, TPS versions and the DSL helpers, import-linter D4 boundary) done 2026-12-08; P2-T9b1 transform library `dcs_transform` (spec compiler, deterministic UUIDv8 core IDs, DuckDB sandbox staging, quarantine and SCD-2 versions in core, tenant schema 0006) done 2026-12-08; P2-T9b2 transform worker (queue `transform`, Control DB role `dcs_control_transform` limited to tenant `rw` credentials, four Fuel lines panel settings) done 2026-12-08; P2-T3a Model Gateway `dcs_model_gateway` (Bedrock Converse and fake providers, versioned prompt files, answers checked against a schema with one repair, `llm_call` metering in Control migration 0007, the `llm_processing` check, the mapping model and its price table in the panel, the model must run in every active region, import-linter D3) done 2026-12-08; P2-T6a1 mapping logic (rule classification, the rule draft, the `map_fields@v1` prompt with the model's answer checked against the draft, the Mapping Spec dry run and the τ_auto decision) done 2026-12-08; P2-T6a2 mapping workflow (queue `mapping`, started by the ingest after profiling, Control DB role `dcs_control_mapping` in migration 0008, τ_auto in the panel, an auto-accepted version starts the load) done 2026-12-08; P2-T13a Model explorer (data-api `GET /v1/core`, `/v1/core/{entity}` with typed filters, `/v1/core/{entity}/{id}` with `source_refs`, attributes and versions; page D-07 `/studio/model`) done 2026-12-08. Milestone A pushed 2026-12-08; milestone B (mapping quality) started: P2-T1a full profiling (top-20 values counted exactly, histograms, mean and deviation, precision; amounts read as `parse_amount` reads them, with their currency; JSON; Excel serials and Unix times as candidate readings; profiler `full-1`; D-02 shows amounts and the most frequent values) done 2026-12-08; P2-T1b1 semantic types and PII class (value detectors with checksums, screened on the sample; header hints; enum and free text), candidate keys up to three columns, event and update times with the history span; profiler `full-2`; D-02 shows them) done 2026-12-09; P2-T1b2 inclusion dependencies (column samples and key Bloom filters written with each profile, tenant schema 0007; links with a containment score both ways, under a tenant lock; D-02 lists them) done 2026-12-09 |
| P3 Floor 3: Engine Bay & Marketplace | ⬜ not started | | | | |
| P4 Floor 1b: API Connectors, OAuth, Catalog | ⬜ not started | | | | |
| P5 Floor 1c: Databases, Bridge Agent, Legacy | ⬜ not started | | | | |
| P6 Floor 1d: Assisted Browser & Concierge | ⬜ not started | | | | |
| P7 Floor 2b: ER, DQ, Graph, Events, Lineage, Drift | ⬜ not started | | | | |
| P8 Commercial: Billing & Entitlements | ⬜ not started | | | | |
| P9 Hardening, Compliance, Launch | ⬜ not started | | | | |

## Deferred items
- Keycloakify theme JAR: source + Vite build verified locally; the JAR is built by the `keycloak-theme` CI job
  (needs Maven + Java). Default Keycloak theme until `DCS_KC_LOGIN_THEME=dcs`.
- WebAuthn as a login factor: TOTP is the enforced second factor in P0 (see PHASE_0_GATE known issues) → P9.
- Per-tenant default Temporal schedules / search attributes (§8.1 step 6): none needed in P0; P2 (DRP refresh) and
  P4 (source syncs) register theirs in `ProvisionTenantWorkflow`.
- Nonce-based CSP for the Next.js apps → P9.
- Break-glass access flow (M-03 / M-12 show empty states) → P9.
- Next.js 16 upgrade, then re-test streaming `loading.tsx` boundaries (removed in P0.5 because of a server-action
  race in 15.5; see PHASE_0_5_GATE known issues) → P9.
- zod 4 upgrade (HIGH advisory GHSA-mrhx-c7xc-m3w5 on zod 3) → next dependency pass.

## Open questions
See `docs/OPEN_QUESTIONS.md`. All resolved (F2: GLM 5 on Bedrock, the same model in every region, since 2026-12-08; editable in the panel). Deferred by
the founder: Q7's retention period (after app completion), F6's final product name.
