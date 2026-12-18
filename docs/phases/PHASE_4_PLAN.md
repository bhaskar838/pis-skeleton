# Phase 4 Plan — Floor 1b: API Connectors, OAuth, Catalog, Onboarding Discovery

Spec references: §0, §2, §5.1–5.5, §5.7 (cloud-drive entry point), §5.11, §5.12, §6.4 (templates before the model),
§8.2, §8.5, §8.6, §8.8, §9 (O-02, O-03, O-05, S-02, S-03, M-04; S-01, S-08, S-09, T-01 and H-01 updated), §10.1
(catalog, acquisition plan, sources, connector ops, OAuth, hooks), §11.1 (`connector_catalog`, `catalog_candidate`,
`connector_version`, `source`, `credential`, `sync_state`, `sync_run`, `acquisition_plan_item`), §13 Phase 4, §14.1,
§14.2, §14.4, §14.5, §16 R2, R4, R7, §17.1, §17.7.
Founder rules in force: ADR-0011 (operator-owned values are panel settings), MFA always on, ADR-0012 regions,
ADR-0003 (dlt as the connector runtime; Airbyte only through its MIT protocol, licence-checked), ADR-0004 (an
in-house OAuth broker on Authlib, provider configs as data), plan D4 of Phase 2 (no LLM on the data path).

**Objective:** an owner lists the tools the business uses and gets an Acquisition Plan in under 5 seconds. The owner
connects 25 SaaS systems by OAuth or by key, with incremental syncs, schedules and webhooks. Each sync lands in raw
and flows through the existing pipeline, mapped by pre-built CBM templates (no model for a known connector), and the
toolkit updates.

**Out of scope:** database and Bridge channels (P5) and the assisted browser and AI navigator (P6). O-03 names these
channels where the router picks them and offers files meanwhile. Also out: applying hard deletes and schema drift to
core (P7, §6.10), plans and billing (P8; this phase stubs the minimum sync interval as P3 stubbed the primary cap),
live vendor webhooks on a public address (staging, P9), Account Aggregator (P9+), email bodies (P1-Q7), and HR
connectors (none in the 25).

**Status: approved by the founder (BHASKAR2411) on 2026-12-18:** "Phase 4 go", then "approved" to the plan with the
proposals for questions 1 to 8 (recorded as P4-Q1 to P4-Q8 in `docs/OPEN_QUESTIONS.md`).

## 1. Architecture decisions (approve or change)

| # | Decision | Why | Alternative |
|---|---|---|---|
| D1 | **One new contract, `contracts/connector_spec.v1.json`**: §17.7's `spec()` (auth kinds and their fields, `config_schema`, streams, rate limit). S-03 draws its form from it and the contract suite checks it. **Ingestion Manifest v1 is unchanged**: it already carries `channel: API`, `connector`, `window` and each stream's `cursor_field` and `state_after`. Catalog entries get a JSON Schema in `catalog/schema.json`: internal data, not a cross-team contract. | §0.1.3; the web app and the suite read the spec. | Specs as code only |
| D2 | **Connector SDK on dlt** (`packages/py/dcs_connector_sdk`, ADR-0003): the §5.4 Protocol (`spec`, `check`, `discover`, `read`). dlt's REST client, paginators and declarative `rest_api` config do the HTTP work. DCS keeps the state (`sync_state` in the Control DB, checkpointed after every committed batch part), writes the landing pages (`.jsonl.zst`) and the Bronze Parquet itself, and writes the manifest. No dlt pipeline or destination. The first task is a spike proving that dlt's incremental cursors run on state we hand in. If they cannot, we use dlt's REST client and paginators alone, which need no state. Connectors are Python packages in `connectors/<id>/`, mostly declarative, in the acquire worker's image; `connector_version` records each version a release ships. | §5.4; replayable raw bytes; one place for state. | dlt pipelines with a filesystem destination |
| D3 | **An acquire worker** (`services/acquire_worker`, queue `acquire`) runs `SyncSourceWorkflow`: check, then for each chosen stream read, write landing and Bronze, checkpoint, write the manifest, then `registry.register_batch` on the control worker, as files do (§5.12). Its own Control DB login `dcs_control_acquire` reads sources, sync state, its sources' credentials (a restrictive policy) and the OAuth apps' secrets; it writes `sync_run` and `sync_state`. It opens no tenant DB and imports no Model Gateway (import-linter). **Egress guard:** a vendor host comes from the connector. A host the owner types (WooCommerce, Odoo) is resolved and refused when private, link-local or the metadata address, and each redirect is checked again. | §5.4, §5.5 ("only acquire-worker … decrypt"), §8.8 SSRF. | Syncs in the parse worker |
| D4 | **Secrets never rest in plaintext outside the acquire worker.** control-api encrypts a secret field the moment it arrives, to the acquire worker's public key (X25519, HKDF, AES-256-GCM; the private key is deployment-owned), and passes the ciphertext to `StoreCredentialWorkflow`. The worker seals it with `dcs_vault` (the tenant's key, `aad` tenant / source / kind). An OAuth callback's code reaches the worker the same way, and the worker exchanges it. Fields are write-only: no route returns a secret, and nothing logs one (tests for both). | §5.5; Temporal history never holds a secret. | control-api seals with the tenant key itself (simpler, but then it can open them too) |
| D5 | **OAuth broker** (ADR-0004): `oauth_providers/<provider>.yaml` gives the auth and token URLs, scopes per stream, PKCE, refresh semantics (rotating refresh tokens), lifetimes, revocation URL and a cheap probe endpoint. `GET /v1/oauth/{provider}/start` signs a state (10 minutes, bound to the session, organisation and source, single use); `/v1/oauth/callback` hands over the code (D4). A **`TokenWorkflow` per OAuth source** refreshes 10 minutes before expiry and is the only refresher: a sync's 401 asks it, so two refreshes never race over a rotating refresh token. It probes the token every 5 minutes. A refused refresh or probe → source `needs_reauth`, audited, with a notification to members who hold `sources:write` (in-app and e-mail) and H-01's re-auth tile (ADR-0108). | §5.5; acceptance 4 ("within 5 min"). | Refresh only when a sync fails (revocation found up to an hour late) |
| D6 | **Schedules and freshness**: a Temporal Schedule per source (`sync:<tenant>:<source>`), kept in step by `SourceSchedulesWorkflow` as ADR-0103 does for tools. API sources default to hourly (§5.11), with the stub plan's minimum interval from the panel until P8; overlap `SKIP`; paused with the source. Freshness SLO per source (panel: twice the interval). A stale source notifies once per episode and shows in S-01 and S-08. The DRP contract does not change: its `freshness_hours` follows the data. | §5.11, ADR-0039's promise. | Cron in a worker |
| D7 | **Webhooks**: `POST /v1/hooks/{connector}/{source_id}` on control-api answers 404 for an unknown or disabled hook, caps size and rate, writes the body and the headers the signature needs to the tenant's `inbox/` prefix (no Object Lock, one-day lifecycle) and signals `WebhookWorkflow` on queue `acquire`. That workflow verifies the signature with the source's or the app's secret, drops and counts forgeries, and turns verified events into a micro-batch of the same streams. A vendor's handshake GET is answered per connector. | §5.4; unverified bytes never reach locked landing. | Verify in control-api (it would need the secrets) |
| D8 | **Rate limits**: Redis token buckets per (connector, tenant, credential) and per connector app (vendor quotas are often per app), `Retry-After` honoured, exponential backoff with jitter, 429 and 5xx retried. Defaults come from `spec()`; M-04 may lower them. | §5.4, §14.4. | Per-worker sleeps |
| D9 | **Templates for every connector's streams** (§6.4, R7): templates bound to the connector as `parser` and to the stream (ADR-0067), so a known stream maps with no model. Each connector has templates covering at least 90% of its streams. **A stream's later batches keep its accepted mapping**: while the schema is the same or only adds columns, the mapping worker copies the live version for the new dataset (provenance `carried:<spec ID>`, no model, auto-accepted once its dry run passes, and the TPS does not change). A changed schema is mapped afresh and goes to review; drift proper is P7. Facts update in place, dimensions keep SCD-2 (ADR-0058). | An hourly sync must not ask a person or a model every hour. | A spec per stream instead of per dataset (changes ADR-0044) |
| D10 | **Cassettes and a vendor simulator**: one VCR cassette per stream, scrubbed (a scrubber plus a gitleaks rule). Where no account exists, cassettes are **synthetic**: written from the vendor's API reference (shapes, pagination, cursors, error bodies) with Faker data, marked `synthetic` with the reference URL. Recorded ones replace them when the accounts exist (question 1). For `make dev`, CI and the demo, a **vendor simulator** (dev and CI only) serves the cassettes and a mock OAuth authorisation server. Connectors point at it only when the deployment says so; a tenant can never choose it. | §14.2 (never live in CI); §13's E2E with mock OAuth. | Live sandboxes in CI |
| D11 | **Catalog**: one YAML per system in `catalog/seed/` (§5.3), checked against `catalog/schema.json` and loaded into `connector_catalog` on deploy. The seed is the release's truth for research data (coverage, objects, gaps, evidence URL and date). M-04 changes operator-owned values only: enabled, aliases, notes, rate-limit overrides, all audited. Search uses `pg_trgm` and a `tsvector` (bootstrap creates the extension, as for pgvector). `docs/research/connector_coverage.md` is generated from the seeds, so the two never disagree. **Never `FULL` without evidence**: an entry I cannot verify stays a hypothesis and does not count toward the 150. | §5.3, P4-T1; ADR-0011. | Catalog edited only in the database |
| D12 | **Acquisition Router** (§5.2) is rules, apart from one model call. The typed name is matched by trigram and aliases first. Only when nothing is close enough does the **mapping worker** (it holds the Model Gateway, import-linter D3) ask `normalise_tool@v1`, with the name and the top 20 candidates' IDs and names. The answer must be one of them or "none", and O-02 shows it as "Did you mean…?" for the owner to confirm: never picked silently. Organisations with LLM processing off get the trigram match alone. The call is cached, metered and limited to 3 s, so the plan stays under 5 s. Unknown tools become `catalog_candidate` rows. | §5.2 "proposal only"; §0.1.4. | The LLM picks the catalog entry |
| D13 | **Cloud-drive pickers** feed `IngestFileWorkflow` (§5.7 entry point 4): Google Drive and Sheets through Google Picker with the `drive.file` scope only (the picked files, nothing else; Sheets exported as xlsx), OneDrive and SharePoint through Microsoft's file picker and Graph, Dropbox through its Chooser. A picked file or folder becomes a source whose sync fetches what changed (the file's version or hash) into landing. | §5.7; least access. | Full-drive scopes |

New ADRs (numbers from 0116): the connector spec and SDK; the acquire worker and secrets; the OAuth broker and
tokens; schedules, freshness and webhooks; rate limits and resume; the catalog and the research spike; the Acquisition
Router; mapping API streams and carrying specs; cassettes and the vendor simulator; the cloud-drive pickers; the
onboarding and source pages. §13's P4-T10 says "ADR-0011 go/no-go", but ADR-0011 is the control panel's, so the
Airbyte spike (question 4) would get the next free number.
New contract: `contracts/connector_spec.v1.json`.

## 2. Control-panel settings this phase adds (ADR-0011)

Wheels:
- Sync scheduling: default sync interval per channel (API 60 minutes) and the stub plan's minimum interval (15
  minutes) until P8. Freshness SLO as a multiple of the interval (2×). The backfill look-back (default: all history).
- Run limits: the most concurrent syncs per organisation (2) and the largest Bronze part (rows and MiB).
- Webhooks: the largest body (1 MiB), how long they are batched (30 s) and the rate cap per source.
- Tokens: when tokens are refreshed (10 minutes before expiry) and probed (every 5 minutes).
- Catalog: the trigram score below which the model is asked (0.6) and each connector's enabled flag and rate-limit
  override (M-04).

Fuel lines: tool-name normalisation on or off.

Electricals (staff admins only): each OAuth provider's client ID and secret, the webhook secrets that belong to an
app, and the pickers' keys (Google API key, Microsoft app ID, Dropbox app key).

Deployment-owned (listed read-only): the acquire worker's key pair (its private half never leaves the deployment),
the public callback and webhook base URL, and the vendor simulator switch (dev and CI only).

## 3. Tasks (each ≤ 1 day)

As in Phases 1–3, milestone A is a thin vertical slice and B to D widen it. One commit per task after the full gate;
a report at each milestone end. Tasks may split while building, never merge silently.

| ID | Task | Main files | Status |
|---|---|---|---|
| **A — vertical slice: Razorpay payments reach core and unlock Revenue by Month** |||||
| P4-T4a | `dcs_connector_sdk`: the dlt spike first (D2), then the Protocol, `connector_spec.v1.json`, landing and Bronze writers, the Ingestion Manifest and a cassette harness | `packages/py/dcs_connector_sdk/`, `contracts/connector_spec.v1.json` | |
| P4-T4b | The acquire worker: `SyncSourceWorkflow`, Control migration 0019 (`sync_state`, `connector_version`, source status `needs_reauth`, run trigger `webhook`), its login `dcs_control_acquire`, the egress guard, its compose service | `services/acquire_worker/`, Control migrations | |
| P4-T5a | Key and basic-auth sources: `POST /v1/sources` for channel `api`, `PATCH`, `POST .../check`, `.../discover`, `.../sync`; D4's write path (`StoreCredentialWorkflow`); write-only fields, audit, isolation tests | `control_api/connectors.py`, `routers/sources.py`, `acquire_worker/credentials.py` | |
| P4-T7a | `razorpay` (payments, orders, refunds, settlements, invoices, customers, subscriptions): cassettes, templates, golden core rows; D9's carried specs for later batches; an integration test from cassette to the assessment offering Revenue by Month | `connectors/razorpay/`, `dcs_cbm/templates/`, `mapping_worker/` | |
| P4-T9a | S-03 for key-auth connectors (form drawn from `spec()`, test, streams, sync now); S-08 and S-09 for API sources (streams, per-stream counts) | `apps/web/app/(app)/sources/new/api/[connector]/`, `sources/[sourceId]/` | |
| **B — OAuth, schedules, webhooks, catalog, router** |||||
| P4-T5b | OAuth broker: provider YAMLs, start and callback, signed state and PKCE, the worker's code exchange, a mock authorisation server; tampered, replayed and cross-tenant callbacks refused | `oauth_providers/`, `control_api/oauth.py`, `acquire_worker/oauth.py` | |
| P4-T5c | Token lifecycle: `TokenWorkflow` (refresh ahead, single-flight refresh on 401, the 5-minute probe), `needs_reauth` with notification and audit, re-authorise in S-08, H-01's re-auth tile | `acquire_worker/tokens.py`, `apps/web/` | |
| P4-T7b | `hubspot`, the OAuth reference connector (contacts, companies, deals, pipelines, owners, products, line items, tickets, engagements), incremental on `updatedAt`, with cassette cursor tests | `connectors/hubspot/` | |
| P4-T6a | Schedules and freshness (D6): `SourceSchedulesWorkflow`, S-08's Schedule tab, the stale notification, S-01's freshness column | `control_api/source_schedules.py`, `apps/web/` | |
| P4-T6b | Rate limits and resume (D8): the token buckets; a worker killed mid-sync resumes from its checkpoint with no duplicates (row hashes compared) | `dcs_connector_sdk/ratelimit.py`, `acquire_worker/` | |
| P4-T6c | Webhook ingress (D7): the route, the inbox, `WebhookWorkflow`; forged, oversized and replayed hooks refused | `control_api/hooks.py`, `acquire_worker/webhooks.py` | |
| P4-T2a | Catalog (D11): seeds and their schema, Control migration 0020 (`connector_catalog`, `catalog_candidate`, trigram and text search), loading on deploy, `GET /v1/catalog`, `GET /v1/catalog/{id}` | `catalog/`, `control_api/catalog.py` | |
| P4-T3 | Acquisition Router (D12): §5.2's rules, `POST /v1/acquisition-plan`, `acquisition_plan_item`, `normalise_tool@v1` on the mapping worker, candidates | `control_api/acquisition.py`, `mapping_worker/normalise.py` | |
| **C — breadth: research, 23 more connectors, drives, pages** |||||
| P4-T1a | Research spike, part 1: CRM, accounting and ERP, payments, e-commerce (~50 entries), each verified with an evidence URL | `catalog/seed/`, `docs/research/connector_coverage.md` | |
| P4-T1b | Research spike, part 2: advertising, analytics, marketing and messaging, support, HR, work management (~55) | `catalog/seed/` | |
| P4-T1c | Research spike, part 3: storage, communication, POS, vertical SaaS, logistics, banking, warehouses, databases (~55) | `catalog/seed/` | |
| P4-T7c | `salesforce` (Bulk API 2.0 for big objects; the edition gate in the catalog), `zoho_crm`, `pipedrive` | `connectors/` | |
| P4-T7d | `freshsales`, `leadsquared` | `connectors/` | |
| P4-T7e | `quickbooks_online`, `xero` | `connectors/` | |
| P4-T7f | `zoho_books`, `odoo` (JSON-RPC; a host the owner types, behind the egress guard) | `connectors/` | |
| P4-T7g | `stripe`, `paypal` | `connectors/` | |
| P4-T7h | `shopify` (GraphQL Admin), `woocommerce` (the owner's host) | `connectors/` | |
| P4-T7i | `amazon_seller` (SP-API; question 3) | `connectors/` | |
| P4-T7j | `meta_ads`, `google_ads`, `linkedin_ads` (daily grain per ad, §5.3.1) | `connectors/` | |
| P4-T7k | `google_analytics_4` (aggregated reports, said so in the UI), `google_search_console` | `connectors/` | |
| P4-T7l | `mailchimp`, `klaviyo` | `connectors/` | |
| P4-T7m | `freshdesk`, `zendesk` | `connectors/` | |
| P4-T8 | Cloud-drive pickers (D13): Google Drive and Sheets, OneDrive and SharePoint, Dropbox → `IngestFileWorkflow`, re-fetching what changed | `acquire_worker/drives.py`, `apps/web/app/(app)/sources/upload/` | |
| P4-T2b | M-04 connector registry: entries with evidence, versions, enable or disable, health and error rates, candidate triage (merge as an alias or mark for research) | `apps/admin/app/(console)/connectors/` | |
| P4-T9b | O-02 tool discovery (catalog search with logos, categories, "not listed", desktop or legacy, files only) and O-03 the plan (channel, coverage and gaps, effort, Connect, checklist) | `apps/web/app/(app)/onboarding/` | |
| P4-T9c | S-02 connector catalog (search, categories, coverage badges, "Request a connector"); T-01's unlock links now go to S-02 (ADR-0095) | `apps/web/app/(app)/sources/catalog/`, `lib/recommendation.ts` | |
| P4-T9d | O-05 onboarding status: a live timeline from connected to toolkit ready, with "needs you: N" | `apps/web/app/(app)/onboarding/status/` | |
| **D — contract suite, security, gate** |||||
| P4-T11 | The connector contract suite generated from `spec()` (§14.4) over all 25; a nightly live job for the accounts that exist (question 1) | `dcs_connector_sdk/contract_test.py`, `.github/workflows/` | |
| P4-T12 | Security: OAuth (state tampering, replay, cross-tenant), SSRF through owner-typed hosts and redirects, webhook forgery, no secret in any response or log, isolation of every new route | `tests/security/`, `tests/isolation/` | |
| P4-T13 | Performance and chaos: the plan for a mixed list of tools in under 5 s (measured), sync throughput, the worker killed mid-sync (§14.1: chaos from P4's gate) | `tests/perf/` | |
| P4-T14 | E2E journey, demo script, ADRs, PROGRESS, gate report | `tests/e2e/specs/phase4.spec.ts`, `docs/` | |
| P4-T10 | Airbyte-protocol adapter spike (optional in §13): **proposed deferred** (question 4) | — | |

35 tasks: A 5, B 8, C 18, D 4 (P4-T10 not counted).

## 4. Tests required (from §13 Phase 4)
- Connector contract suite generated from `spec()`: `check` fails cleanly on bad credentials, `discover` is stable,
  `read` paginates to the end, the cursor never goes backwards, the schema matches the declared one (new columns
  allowed), simulated 429s and 5xx are retried with backoff, a 401 triggers a refresh, the manifest is valid
- VCR replay for every connector stream; no live call in CI; a nightly live job against the vendor accounts that exist
- Resume: the worker killed mid-sync resumes from its checkpoint with no duplicates (row hashes compared)
- Templates: cassette data → core rows equal golden snapshots; later batches of a stream keep their accepted mapping
- OAuth security: tampered state, replayed callbacks and cross-tenant callbacks refused
- Isolation: every new control-api and data-api route classified and attacked with another tenant's IDs
- E2E: onboarding → HubSpot, Razorpay and an unknown tool → the plan shows API, API and files with the AI navigator
  named for later → connect HubSpot (mock OAuth) → data in core → the toolkit updates

## 5. Acceptance criteria
- [ ] 25 connectors pass the contract suite; each has templates mapping ≥ 90% of its streams to the CBM
- [ ] The catalog has ≥ 150 entries with verified coverage and evidence
- [ ] Incremental syncs read only changed data (verified by cassette cursor tests)
- [ ] An expiring token refreshes on its own; a revoked token → NEEDS_REAUTH and a notification within 5 minutes
- [ ] The owner sees the full Acquisition Plan for a mixed list of tools in under 5 s
- [ ] Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011)

**Demo:** Kesari Naturals (D2C, India) lists Shopify, Razorpay, Meta Ads, Zoho Books and "Dukaan" (unknown). O-03
shows API for four and files, with the AI navigator named for later, for the fifth. The owner connects Shopify by
OAuth (the mock provider) and Razorpay by key. O-05 follows the data to core, and T-01's toolkit changes. A token
revoked at the simulator turns the source to "needs re-authorising" and notifies the owner.

## 6. Risks and questions for the founder
1. **Vendor accounts and cassettes.** CI never calls vendors (§14.2), so every stream needs a cassette. Recording
   real ones needs a developer or sandbox account per vendor, which only you can open. Many vendors offer one free.
   WooCommerce and Odoo can run in Docker on the build server, so I can record those myself. Proposal: synthetic
   cassettes written from each vendor's API reference for all 25 now. They are replaced by recordings, and the
   nightly live job turned on, for each account you open. The risk: a synthetic cassette can miss what a real API
   does. Alternative: you open the free accounts first and I record everything.
2. **OAuth apps and a public address.** Each OAuth vendor needs DCS's app registered with its redirect address, under
   your company's details. Google needs verification before more than 100 users. Proposal: build and test with the
   mock provider. Client IDs and secrets go into the panel when the apps exist. Production registrations use the
   real domain before staging (as P1-Q2 did for e-mail-in).
3. **Approval-gated APIs** (§13): Amazon SP-API and LinkedIn's advertising API need the vendor's approval before any
   call, even in a sandbox. Proposal: keep both, built from the published docs with synthetic cassettes and shown as
   "waiting for vendor approval" until approved, because Amazon matters for Indian D2C sellers. Alternative: swap
   them for the next systems in the catalog (for example BigCommerce and Microsoft Advertising).
4. **Airbyte adapter (P4-T10, optional):** proposal to defer it to the backlog. dlt covers the 25, and each Airbyte
   image would need its own licence check (ADR-0003).
5. **Hard deletes:** the weekly full re-read (§5.4) records what disappeared in Bronze. Applying deletions to core
   waits for P7's incremental processing (§6.10). Approve?
6. **Revocation within 5 minutes:** met by probing each OAuth token every 5 minutes, one cheap call per source
   (D5). Approve, or accept detection at the next sync (up to an hour)?
7. **Secrets boundary (D4):** control-api never holds a secret it could decrypt. Approve, or the simpler alternative
   where control-api seals with the tenant key?
8. **Run-file retention** (ADR-0102 left it to P4): tool-run files in `exports/` have no lock and are never deleted
   today. Proposal: a panel setting `engine_bay.run_file_days`, default 365, enforced by an S3 lifecycle rule. A
   run's rows and figures stay; only the copy of the file goes.
9. **Research effort:** about 160 vendor docs read for the spike, from public pages only. No project data leaves.
10. **Size:** the SPEC estimates four weeks; I will build milestone by milestone (A → D) with a report at each end.
