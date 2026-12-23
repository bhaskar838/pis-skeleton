# Phase 4 Gate — Floor 1b: API Connectors, OAuth, Catalog, Onboarding Discovery
Date: 2026-12-23 | Commits: b06231d (the plan) to 30f980c (the open questions' decisions, after P4-T14) | Tag: v0.4.0 | Reviewer: founder

Plan: `docs/phases/PHASE_4_PLAN.md`, approved 2026-12-18 ("Phase 4 go", then "approved" with the proposals for
questions 1 to 8). Its decisions:
- Synthetic cassettes, written from each vendor's API reference, for every stream until DCS has the vendor's account;
  WooCommerce, Odoo and Shopify recorded from instances on the build server (P4-Q1).
- A mock OAuth server, the vendor simulator, until DCS's apps are registered with the vendors (P4-Q2).
- Amazon SP-API and LinkedIn's advertising API kept, shown "waiting for vendor approval" (P4-Q3).
- Airbyte deferred (P4-T10, P4-Q4); hard deletes recorded in Bronze, applied in P7 (P4-Q5).
- A token probe every 5 minutes (P4-Q6); secrets opened by the acquire worker alone (P4-Q7); run files kept 365 days
  (P4-Q8).

The architecture decisions are ADR-0116 to ADR-0151. The work ran on the build server (Oracle ARM64, 2 cores, 12 GB;
Docker is off on the PC) and on CI's x86 runners. No vendor was called: every connector test, the dev stack and CI
read cassettes, the dev stack and CI through the vendor simulator. In dev and CI the mapping model is the fake
provider.

## Acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | 25 connectors pass the contract suite; each has templates mapping ≥ 90% of its streams to the CBM | ✅ 24 of 25 for templates (P4-Q12) | **Contract suite** (P4-T11, ADR-0149): `dcs_connector_sdk.contract_test` runs its eleven cases from each connector's spec and cassettes; every connector package's tests call it with their own config, and `tests/connector_contract` fails when one does not. All 28 packages pass: the 25 API connectors and the three drives (Google Drive with Sheets, OneDrive with SharePoint, Dropbox), each at a 95 % coverage floor. **Templates** (`dcs_cbm/templates/<id>.py`, `tests/connector_templates`): each stream's cassette goes through Bronze, the profiler, the template and the dry run to golden core rows, auto-accepted with no model. 102 of the 104 API streams have one (98 %). Every connector is at 100 % except HubSpot, 12 of 13 (92 %: line items name their deal by association, mapped by the rules and a person), and Google Search Console, 0 of 1. Its rows (clicks and impressions by query and page) have no place in the CBM yet (ADR-0141 §4, P4-Q12). The drives produce files, which the file pipeline maps |
| 2 | The catalog has ≥ 150 entries with verified coverage and evidence | ✅ | `catalog/seed/`: 201 entries, 161 verified with `verified_source` and `verified_at` (57 `FULL`, 79 `PARTIAL`, 23 `NONE`, 2 `EVENTS_ONLY`); no `FULL` without evidence (`catalog/schema.json` and the seed tests). The other 40 are hypotheses, said so in `docs/research/connector_coverage.md`, which `make codegen` writes from the seeds |
| 3 | Incremental syncs read only changed data (verified by cassette cursor tests) | ✅ where the API allows | The contract suite reads every stream to its last page and fails if a cursor moves back (ADR-0149). Each connector's tests replay its next sync from the stored state, from the cursor inclusive, with the records at it kept as hashed keys so none is read twice (ADR-0116). Ad and analytics reports read their restated days again (`lookback`, ADR-0138); the drives fetch only a file whose checksum or tag changed (ADR-0147). Freshsales and Zoho Books offer no filter by last change, so their streams are read whole each sync, and the loader keeps one row per record (ADR-0131, ADR-0134) |
| 4 | An expiring token refreshes on its own; a revoked token → NEEDS_REAUTH and a notification within 5 minutes | ✅ | `TokenWorkflow` (ADR-0123, ADR-0151) refreshes ahead of expiry and probes every `wheels.token_probe_minutes` (5). `acquire_worker/tests/test_token_workflow.py` runs it on Temporal's time-skipping server: refreshes at 0, 20 and 40 minutes for 30-minute tokens, probes every 5. A token revoked at the vendor is refused at the next probe, the forced refresh is refused too, and the source is marked `needs_reauth` once, its managers notified. `test_simulator_flow.py` does the same against the real simulator's revocation. **Demo:** Shopify's tokens revoked at the simulator; S-08 asked for a new sign-in after 275 s and the owner was notified |
| 5 | The owner sees the full Acquisition Plan for a mixed list of tools in under 5 s | ✅ | `tests/perf/specs/acquisition.perf.spec.ts` (P4-T13): five tools picked and two typed on O-02, "Make my plan" to O-03's seven items, five runs on the build server's stack: median 1,138 ms (998 to 1,335) |
| 6 | Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011) | ✅ | **Panel settings, 14 single values and 29 app values:** Wheels: the API sync interval and its floor, the freshness factor, syncs at once per organisation, the token refresh-ahead and probe minutes, the largest webhook, the webhook batch window and rate, and the catalog match score. Fuel lines: tool-name normalisation. Engine bay: run-file days (P4-Q8). Electricals: Google Picker's browser key and app ID, and each OAuth provider's client ID and secret (and Amazon's app ID), generated from the provider files. M-04 holds each connector's enabled flag, aliases, notes and rate override, operator values kept in the catalog table. **Deployment-owned:** the acquire worker's transit key pair, the OAuth callback address and state signing key, the vendor simulator's addresses and the private hosts it may reach (dev and CI only, refused in staging and prod). **Not operator values:** Bronze's part size, shared with the file parsers' layout, and the backfill look-back, each connector's own start setting (ADR-0151). Plan §2 listed these, and checking this criterion found four built as constants or not at all. P4-T14a added them |

## Tests required by §13 P4

| Test | Where | Result |
|---|---|---|
| Connector contract suite from `spec()`: check fails cleanly, discover stable, read paginates to the end, cursor never backwards, schema as declared, 429 and 5xx retried with backoff, 401 refreshes, manifest valid | `dcs_connector_sdk.contract_test` (ADR-0149): `spec`, `check` (and a refused one), `discover` (twice, equal), `read` (every stream to its last page, primary keys present, cursor monotone), `retry_429`, `retry_5xx`, `unauthorized` (a 401 read as `unauthorized`, which the sync turns into the token workflow's refresh, ADR-0123), `manifest` (the batch's Ingestion Manifest validated), plus three security cases (ADR-0150). Every connector's tests run it | ✅ 28 of 28 |
| VCR replay for every connector stream; no live call in CI; a nightly live job | One cassette per stream and per check under `connectors/<id>/cassettes/`, replayed on the production session (`testing.replay_session`); `scrub_errors` refuses real credentials and gitleaks scans them. `connectors-live.yml` runs `dcs_connector_sdk.live` nightly over the 28, counts only, each skipped until its `DCS_LIVE_<CONNECTOR>` secret exists (none yet, P4-Q1) | ✅ |
| Resume: the worker killed mid-sync resumes from its checkpoint with no duplicates (row hashes compared) | `acquire_worker/tests/test_activities.py` (P4-T13): the real `SyncSourceWorkflow` on Temporal's test server; its worker is shut down once the first stream's checkpoint is stored; a new worker resumes from the last heartbeat, reads only the remaining stream and lands one manifest whose row hashes equal an uninterrupted sync's. Plus the checkpoint tests (ADR-0126) | ✅ |
| Templates: cassette data → core rows equal golden snapshots; later batches keep their accepted mapping | `tests/connector_templates` (golden core rows per stream, `DCS_UPDATE_GOLDEN=1`); `test_razorpay.py`'s integration test: the first sync loads through templates into a real tenant, the next sync's dataset carries the stream's mapping and updates the same payments in place (ADR-0120) | ✅ |
| OAuth security: tampered state, replayed callbacks and cross-tenant callbacks refused | `control_api/tests/test_oauth.py`: tampered and foreign states, a state used once, an expired one, another organisation's or person's, a deleted source's; regional and account-host callbacks checked; refusals before anything is sent. The threat table in ADR-0150 | ✅ |
| Isolation: every new control-api and data-api route classified and attacked with another tenant's IDs | `tests/isolation`: every Phase 4 route (sources and their operations, OAuth, hooks, catalog, acquisition plan, drives and picks), each added with its task; the acquire worker's login (`test_acquire_role.py`) | ✅ 332 passed |
| E2E: onboarding → HubSpot, Razorpay and an unknown tool → the plan shows API, API and files with the AI navigator named for later → connect HubSpot (mock OAuth) → data in core → the toolkit updates | `tests/e2e/specs/phase4.spec.ts` (P4-T14): a new customer lists HubSpot and Razorpay from the catalog and types "Dukaan Billing". O-03 plans "Connect the app" for both and "Upload exports" with "Browser recipe" named for the third. HubSpot is connected by OAuth at the simulator's sign-in page and synced; Razorpay by its key and synced. O-03 ticks both, O-05 reaches "Readiness" (the first load's DRP), and T-01 offers Revenue by Month from Razorpay's payments | ✅ 6 passed on the build server's fresh stack, after Phases 0, 2 and 3's journeys passed on it |

## Performance and chaos (P4-T13)

| Measure | Result | Where |
|---|---|---|
| The Acquisition Plan for seven tools (O-02 → O-03) | median 1,138 ms over 5 runs: 998, 1,053, 1,217, 1,335, 1,138 (target < 5,000) | `tests/perf/specs/acquisition.perf.spec.ts`, the build server's stack |
| Sync throughput | 21,971 records/s: 21,000 records over 501 pages in 1.0 s through the real extract (landing, Bronze, manifest); the floor is 300 | `test_activities.py` `test_sync_throughput_…`, the build server |
| A worker killed mid-sync | resumed by a new worker from Temporal's last heartbeat: the stored stream is not read again, every row lands once | `test_activities.py` `test_a_worker_killed_mid_sync_…` |

## Test summary

Final run on the build server, 2026-12-23, on P4-T14's tree. The fast gate is CI's lint, type-check, unit and web
jobs; the integration run is CI's python-integration job:

unit: services 2828 ✓, 1 skipped (integration tests deselected) · libraries and floors 4589 ✓ (authz 522, vault 66,
dsl 888, the 28 connectors 737 and the tool runner's plan, outputs and launcher 96 at 100 %; cbm 397, model gateway
150, contracts 374, tool SDK 78, transform 69 and the connector SDK 382 at 98.7 to 99.96 %; sandbox launcher 118 at
98.9 %; the acquire worker's egress, sync, sources, connectors and contracts 107 and common 102 at 97.6 %; mapping
worker 440 at 96.5 %; reference tools 63) · web 473 ✓ · admin 81 ✓ · ui 11 ✓ · api-client 4 ✓ · cbm 4 ✓
corpus: 141 ✓ · mapping benchmark: 124 ✓ · security: 100 ✓ · tool fixtures: 5 ✓ · connector Bronze: 3 ✓ · connector
contract: 3 ✓ · connector templates: 52 ✓
integration (testcontainers Postgres, RustFS, Temporal's test server, the sandbox images): services 3779 ✓, 1 skipped,
coverage 95 % · dsl 468 ✓ · tool SDK 6 ✓ · reference tools 71 ✓ · tool fixtures 1 ✓ · connector templates 1 ✓ ·
transform 89 ✓ · isolation 332 ✓
E2E, the build server's stack: the staff setup and Phases 0, 2 and 3's journeys 19 ✓ on a fresh stack, Phase 4's
journey 6 ✓, the demo 7 ✓, the perf spec 2 ✓

## Demo script result

`tests/e2e/demo/phase4.demo.ts` (`-c demo.config.ts`, by hand) on the build server's stack, 7 passed:

1. **Kesari Naturals**, a D2C brand in India with its books in rupees, signs up and accepts the DPA.
2. **O-02 → O-03:** Shopify, Razorpay, Meta Ads and Zoho Books picked in the catalog's search, "Dukaan" typed. The
   plan (847 ms from the click) is "Connect the app" with full API coverage for the four, and "Upload exports" for
   Dukaan, with "Browser recipe" named as the other way.
3. **Shopify by OAuth:** the shop's address on S-03, the simulator's sign-in page, Allow, back to S-08 signed in.
4. **Razorpay by its key:** connected, tested and synced: 7 tables, 16 records.
5. **O-05:** 2 sources connected, 16 rows read, 7 datasets profiled, readiness measured, 2 tools recommended;
   Mapping says "Needs you: 1" for the invoices' line items (Known issues: child tables).
6. **T-01:** Revenue by Month, primary, 80% relevant, "Recommended because you earn through one-off sales".
7. **Revocation:** the simulator revokes Shopify's tokens; the next probe is refused, the refresh too, and S-08 says
   "Sign in again" after 275 s; X-01 has "A data source needs a new sign-in".

| Step | Screenshot |
|---|---|
| O-02, the owner's tools | [01](assets/P4/01-o02-tools.png) |
| O-03, the plan | [02](assets/P4/02-o03-plan.png) |
| S-03, Shopify's form | [03](assets/P4/03-s03-shopify.png) |
| The simulator's sign-in page | [04](assets/P4/04-mock-provider-sign-in.png) |
| S-08, Shopify signed in | [05](assets/P4/05-s08-shopify-signed-in.png) |
| S-08, Razorpay synced | [06](assets/P4/06-s08-razorpay-synced.png) |
| O-05 | [07](assets/P4/07-o05-status.png) |
| T-01 | [08](assets/P4/08-t01-recommendation.png) |
| S-08, Shopify asking for a new sign-in | [09](assets/P4/09-s08-shopify-sign-in-again.png) |
| X-01, the notification | [10](assets/P4/10-x01-notification.png) |

Found by the journey and the demo, and fixed in P4-T14: the simulator refused a revoked token only as a bearer, so a
token revoked in Shopify's own header (`X-Shopify-Access-Token`) still read; X-01 named Phase 3 and 4's notifications
by their type (`source.needs_reauth`), now words from `lib/notifications.ts`. The journey, the demo and the perf spec
had their own waits fixed: "Sync now" goes on to the run's page, O-05's readiness comes with the first load, and O-02
keeps no list until a plan is stored.

## Contracts changed
One new contract, so no existing one changed and there is no version bump: Connector Spec v1
(`contracts/connector_spec.v1.json`, ADR-0116). Ingestion Manifest v1 is unchanged: it already carried `channel: API`,
`connector`, `window` and each stream's state. Catalog entries have a JSON Schema in `catalog/schema.json`: internal
data, not a contract. Control DB migrations 0019 to 0026: sync state and connector versions, OAuth states, source
freshness, webhook secrets, the catalog, the acquisition plan, M-04's operator values and a drive's picked files.
OpenAPI grows:
- **control-api:** API sources and their operations (check, discover, sync, files, browse), OAuth start and callback,
  webhook intake and secrets, the catalog and catalog requests, the acquisition plan, M-04's connector registry.
- **data-api:** none new.

## Known issues / deferred

| Item | Detail |
|---|---|
| Synthetic cassettes | Every stream but WooCommerce's, Odoo's and Shopify's comes from the vendor's API reference, not a recording. A real API can differ (P4-Q1); the nightly live job and a recording replace each as the founder opens the vendor's account |
| OAuth apps | No vendor app is registered yet, so every sign-in in dev and CI is the simulator's (P4-Q2). Amazon and LinkedIn show "waiting for vendor approval" (P4-Q3) |
| Shopify in the simulator | Shopify's recorded GraphQL queries name the sync's start time, so the simulator serves Shopify's sign-in and check but not a sync; its sync is proven by the connector's own tests, which replay with a fixed clock |
| Search Console | No template until the CBM has a place for its rows (P4-Q12): its batches wait for the rules and a person |
| Hard deletes | Found by the weekly full read and recorded in Bronze; applying them to core waits for P7 (P4-Q5) |
| Webhooks on a public address | Built and tested with signed cassette events; a vendor reaches them once staging has a public address (P9) |
| Child tables | A child table whose rows name their parent by row number (an invoice's line items, a pipeline's stages, an owner's teams) has no template (ADR-0119): after a first HubSpot and Razorpay sync, 17 of 20 datasets load on their own and O-05's Mapping says "Needs you: 3" for the rules' drafts of the other three |
| Open questions | Decided by the founder on 2026-12-23 (`docs/OPEN_QUESTIONS.md`): **P4-Q9** Razorpay's invoices paging settled by its first recording, before it serves customers; **P4-Q10** GymBrain not seeded until its owner documents it; **P4-Q11** cloud warehouses route to files until Phase 5's database channel; **P4-Q12** Search Console's CBM entity with Phase 5's CBM additions; **P4-Q13** monograms, a logo only where the brand's terms allow it |
| Dev stack: Object-Locked test data | The build server's stack was reset for the journeys and the demo, its volumes removed. Objects written since (the journeys', the demo's and the perf run's Bronze, landing pages and manifests) stay locked for 30 days (compliance lock), so a reset removes the volumes rather than the objects |

## Go / No-Go: ☒ GO ☐ NO-GO   — signed: founder (BHASKAR2411), 2026-12-24 ("close Phase 4", given in the build chat after green CI: run 51401069408 on 30f980c; recorded by the builder)

Builder's assessment: five of the six acceptance criteria are met in full with test evidence. The first holds for the
contract suite, which every connector passes, and for templates on 24 of 25 connectors: Google Search Console waits
for a place in the CBM (P4-Q12). Every test §13 asks for exists and passes. The journey and the demo pass on the build
server's stack, and the plan for seven tools shows in about 1.1 s against 5 s. Their runs found two defects the unit
and integration tests had missed, both fixed in P4-T14: the simulator answered a revoked token sent in Shopify's
header, and X-01 named the new notifications by their types. P4-T13's own tests needed fixing before they passed: the
stand-in shop's rate limit capped the throughput figure, and the chaos test killed its worker before Temporal held the
last heartbeat. What remains is outside the build: no vendor account or OAuth app yet (P4-Q1, P4-Q2), so every sync in
dev and CI reads cassettes; Airbyte is deferred (P4-T10); webhooks wait for a public address (P9). Recommendation: GO
once GitHub CI is green on the pushed commits.

At GO: CI run 51401069408 on 30f980c is green in all 8 jobs: security, python-quality, python-unit,
python-integration, web, keycloak-theme, images and e2e-smoke. P4-Q1 to P4-Q13 are decided (`docs/OPEN_QUESTIONS.md`):
P4-Q1, P4-Q2 and P4-Q9 wait on the vendor accounts and apps only the founder can open, P4-Q10 on GymBrain's owner,
and P4-Q11 and P4-Q12 are carried into Phase 5.
