# Phase 3 Gate — Floor 3: Engine Bay & Marketplace
Date: 2026-12-17 | Commits: eff50ca (P3-T1) to 3577c0e (the fix after P3-T16b) | Tag: v0.3.0 | Reviewer: founder

Plan: `docs/phases/PHASE_3_PLAN.md`, approved 2026-12-12. Its decisions:
- gVisor runs on the build server and in CI. The Kubernetes backend is tested on a k3s on the build server.
  Staging, with deployment, comes in P9 (P3-Q1).
- Northwind's members create its parties, and revenue falls back to payments (P3-Q2).
- One stub plan from the panel, with add-ons free in dev (P3-Q4).
- Images are signed with cosign (P3-Q3).

The architecture decisions are ADR-0082 to ADR-0115. The work ran on the dev stack on the build server (Oracle ARM64,
2 cores, 12 GB; Docker is off on the PC), with every tool under gVisor (`runsc`), and on CI's x86 runners, also under
gVisor.
In dev and CI, the mapping model is the fake provider, which echoes the rule draft.

## Acceptance criteria

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | A new tool image, with no exoskeleton code change, can be imported, assigned, activated and run: proven by building a 10th dummy tool during the gate | ✅ | **The tool:** `engine/gate_tool` is `acme.membership_plans`, members by plan as a table and a chart. It was built only from the engine guide, `engine/README.md` (P3-T10). Its files are the guide's code blocks byte for byte (`test_guide.py`). **The test:** `services/tool_runner/tests/test_runs_docker.py` `test_a_tool_built_from_the_guide_alone_is_imported_assigned_activated_and_run` builds, pushes and signs it. It is imported by digest, passes its contract test in the sandbox, is published, assessed Primary for a gym with memberships, activated and run through the real launcher under gVisor. The exoskeleton's code did not change |
| 2 | All InsightResult block types render correctly (visual regression snapshots) | ✅ | **Unit tests:** `components/insight-blocks.test.tsx` checks the words, figures and links of every block type from the contract's own example (P3-T8b1, ADR-0105). **Snapshots:** the Phase 3 journey runs a fixture tool that emits that example, and snapshots each of the eleven blocks on T-05 on its own (`tests/e2e/specs/phase3.spec.ts-snapshots/`, P3-T8b2, ADR-0115). Playwright runs in its own image in CI and on the build server, so the browser and fonts are the same. Baselines were recorded on the build server, then matched again on a fresh stack |
| 3 | Assessment re-runs automatically when the DRP changes, and T-01 shows a diff | ✅ | **Trigger:** a load or replay that writes a new DRP asks for the toolkit's assessment through the control worker (`transform_worker` `test_a_load_that_writes_a_new_drp_asks_for_an_assessment`, `…replay…`, ADR-0092 §6). A version is kept only when what it says changes. **Diff:** T-01 lists "Since the last assessment" (ADR-0095). **E2E:** the journey uploads invoices, and the next T-01 says "Revenue by Month is unlocked: now primary". The demo shows the same for Northwind's payments |
| 4 | The sandbox has no egress (verified with a network test) and runs under gVisor in staging (P3-Q1) | ✅ per P3-Q1 | **Egress:** the launcher's Docker test, the sandbox security suite (P3-T14) and the Kubernetes test each run a hostile tool that reaches the database and nothing else: no outside address, the cloud metadata address, DNS, another host port, the kubelet or the API. **gVisor:** under `runsc` on the build server and in CI (P3-T7e1, ADR-0113); the probe reads gVisor's kernel, never the host's. **Kubernetes:** the Job backend (RuntimeClass `gvisor`, a NetworkPolicy per run, a node pool) passed 8 of 8 on k3s on the build server (P3-T7e2, ADR-0114). **Staging:** none exists. Per P3-Q1 it comes with deployment in P9 |
| 5 | Rolling chassis demo passes end-to-end on staging (P3-Q1) | ✅ per P3-Q1 | The demo passes on the build server's stack under gVisor (below). Per P3-Q1, the demo on staging waits for P9 |
| 6 | Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011) | ✅ | **Panel settings:** 13 in `config/catalog.py`. Engine bay: the sandbox's CPU, memory, timeout, output and retries caps, log lines, the monthly sandbox minutes, the relevance to offer a tool and to make it primary, the primary cap, free add-ons and the entitlement cache. Electricals: the tool signing key, a guarded setting. **Deployment-owned, in control-api's settings:** the tool registry and the launcher's socket (Electricals, read only). **Deployment-owned, the launcher's own:** its ceilings (`DCS_LAUNCHER_*`, ADR-0086), runtime (ADR-0113) and backend and cluster (ADR-0114) describe the host or cluster |

## Tests required by §13 P3

| Test | Where | Result |
|---|---|---|
| Contract: every reference tool passes `dcs-tool contract-test`; a tool with an invalid manifest or output is rejected with clear errors | `engine/reference_tools/tests/test_contract.py`: the nine tools against the fixture tenants. Three broken versions of `ref.echo` are rejected, each with its error by place and rule: one reads `core`, one an unknown view, one emits an undeclared block. `test_every_reference_tool_passes_the_contract_test_in_the_sandbox` runs the same suite in the sandbox, as an import does (ADR-0111) | ✅ |
| Sandbox security: egress, a write outside `/dcs/out`, reading `core` directly, a fork bomb: blocked or killed, each asserted | `services/tool_runner/tests/test_tool_sandbox.py` (P3-T14): `hostile_tool/` is signed, imported, published and run like any tool. Blocked: egress, writes, reading `core`, `results` and the PII vault, other databases. A fork bomb ends the sandbox at the process cap, and a memory bomb is killed. Output, result size, links, FIFOs and odd names are handled. Nothing is left after a run. Also `test_sandbox_docker.py` and `test_sandbox_k8s.py` | ✅ under gVisor |
| Assignment: table-driven (profile, DRP) fixtures → expected Primary / Secondary / Locked sets; cap overflow → Secondary; unlock hints are correct | `services/control_api/tests/test_assignment_table.py` (P3-T15): six whole businesses over the reference manifests at the panel's defaults. The cap at 5, 2, 1 and 0 moves only primary candidates. Each Locked tool's hints name its gaps, their values now and the connectors | ✅ |
| Failure paths: `ref.fail` (retries, then failed), `ref.slow` (timeout), `ref.insufficient` ("needs more data") | `test_runs_docker.py`: `test_fail_is_tried_as_often_as_its_manifest_says_then_fails`, `test_slow_is_stopped_at_its_timeout_and_not_retried`, `test_insufficient_needs_more_data_with_its_message`; parameters refused before a sandbox; a proposal kept open | ✅ |
| Credential lifecycle: the engine DB user exists only during the run (asserted before, during and after) | `test_tool_sandbox.py` `test_a_tool_reaches_its_views_through_its_own_login_and_nothing_else`: the login is the run's own, it has an end, and it exists neither before the attempt nor after it. The runner's credential tests (ADR-0087) | ✅ |
| Isolation: every new control-api and data-api route classified and attacked with another tenant's IDs | `tests/isolation`: every Phase 3 route, each added with its task (registry, assessments, recommendation, marketplace, activation, pause and schedule, runs, results, logs, artifacts, proposals, pins, insights, H-01) | ✅ 285 passed (Phase 2: 231) |
| E2E: from a fresh tenant: upload corpus files → mapping → DRP → assessment → activate toolkit → run → revenue chart | `tests/e2e/specs/phase3.spec.ts` (ADR-0115): staff publish the tool; a new customer's Zoho Books invoices are mapped, completed by the owner in D-03 and loaded; the assessment unlocks Revenue by Month; it is activated and run; T-05 draws the chart with December's rupee total as the test computes it from the file; every block type is snapshotted | ✅ 8 passed in 2.1 min on a fresh stack, with phases 0 and 2 (19 in 3.6 min); CI run 50066124930 |

## Test summary

Final run on the build server, 2026-12-17, on the tree of the fix after P3-T16b (see CI below). The fast gate is CI's
lint, type-check, unit and web jobs; the integration run is CI's python-integration job, with every tool under gVisor:

unit: services 2512 ✓ (integration tests deselected) · libraries and floors 2806 ✓ (authz 504, vault 57, dsl 849
and the tool runner's plan, outputs and launcher 96 at 100 % coverage; cbm 84, model gateway 150, tool SDK 78,
contracts 322 and transform 64 at 99.2 to 99.95 %; sandbox launcher 118 at 98.9 %; common 102 at 97.6 %; mapping
worker 319 at 96.6 %; reference tools 63) · web 373 ✓ · admin 67 ✓ · ui 11 ✓ · api-client 4 ✓ · cbm 4 ✓
corpus: 141 ✓ · mapping benchmark: 124 ✓ (floors kept, calibration up to date, every corpus table's acceptance) ·
security: 96 ✓ · tool fixtures: 5 ✓ (Tool Fixture v1 against its contract)
integration (testcontainers Postgres, RustFS, Temporal test server, the sandbox images;
`DCS_TEST_LAUNCHER_RUNTIME=runsc`, so every tool the tests run is under gVisor): the thirteen services in one pytest
process, as CI runs them, 3193 ✓ in 53 min (1 skipped: the Kubernetes test, k3s stopped; it passed 8 of 8 with
P3-T7e2). On the P3-T16b tree, run per service: control-api 874 · data-api 138 · realtime-gw 12 · parse-sandbox 44 ·
parse-worker 1190 · restore-runner 88 · mail-in 29 · sftp-gateway 42 · transform-worker 37 · mapping-worker 350 ·
parse-docs 88 · sandbox-launcher 122 · tool-runner 178 · service coverage 94 % (floor 80 %) · `dcs_dsl` on
Postgres 438 ✓ · `dcs_tool_sdk` 6 ✓ · reference tools 71 ✓ (95 % floor) · fixture tenants rebuilt 1 ✓ ·
`dcs_transform` 82 ✓
isolation: 285 ✓ (Phase 2: 231)
static: ruff clean; import-linter's contracts kept (the LLM boundary, the Tool SDK, the launcher, the assessment);
`mypy --strict` clean (413 files); `tsc --noEmit` and eslint clean in web and admin; `dcs_cbm.codegen --check` clean
e2e (the build server's stack, reset, on the P3-T16b tree): 19 ✓ in 3.6 min: the staff's first login 1, Phase 0 5,
Phase 2 5, Phase 3 8 (2.1 min; T-05's eleven snapshots match their baselines) · demo script 7 ✓ (4.3 min on a fresh
stack), and after its three fixes 5 ✓ with the two staff steps skipped (2.3 min)

CI on GitHub: Milestones A to C are green up to 1e336f7 (P3-T2b3). Milestone D was pushed on 2026-12-17. On ef055a4
(P3-T16b) every job passed, e2e-smoke included (the snapshots recorded on arm64 matched on x86), except
python-integration, twice. CI runs every service's tests in one process, and there mapping-worker's tests turn INFO
logging on. Then the assessment's `assessed` log line raised `KeyError`: its `created` is a LogRecord attribute. It
raised after the version was kept, so in a worker that logs at INFO, as the control worker does, every assessment
failed and was retried, and pages still showed the recommendation. The build server ran each service on its own and
missed it; it now runs them in one process, as CI does. The fix renames the key, ruff's G101 rejects such a key, and a
test assesses at INFO. CI run 50066124930 on 3577c0e (the fix) is green in all 8 jobs: security, python-quality,
python-unit, python-integration, web, keycloak-theme, images and e2e-smoke

## Demo script result

Run on the build server's stack with `pnpm --filter @dcs/e2e demo` (`tests/e2e/demo/phase3.demo.ts`). On a fresh
stack: 7 passed in 4.3 min. The staff's first login, then five tools published, Northwind's sign-up, upload, review,
toolkit, a chart and an approved proposal. That run found the three defects below. After their fixes it ran again on
the same stack: 5 passed in 2.3 min, with the two staff steps skipped because the staff had already signed in there
(ADR-0115 §2). Screenshot 1 is from the fresh run, 2 to 6 from the second.

Northwind Fitness signs up as a gym (`wellness.gym`) that earns through subscriptions and wants to grow sales and keep
customers coming back. Its books are in rupees. It uploads the corpus's `members.xlsx` and `razorpay_payments.csv`.
Screenshots are in `docs/phases/assets/P3/`:

| # | Screenshot | What it shows |
|---|---|---|
| 1 | `01-m09-tools-published.png` | M-09: Revenue by Month, New Customers by Month, Top Products, Example Proposal and Data Health, each imported by digest, contract-tested in the sandbox and published (2.4 min for the five) |
| 2 | `02-review-queue.png` | D-04: the three branch sheets and the payments, each "not confident enough to accept on its own". The fifth item is the workbook's cells outside its tables, whose dry run did not pass; the demo leaves it (ADR-0020) |
| 3 | `03-payments-workbench.png` | D-03, the payments: the rules' draft links `amount_minor`, `currency`, `paid_at`, the fee and its tax, method and status. The owner accepts it as proposed. The members' sheets give person, party and membership, and are accepted too. D-07: Party 96, Person 96, Membership 96, Payment 60 |
| 4 | `04-toolkit-recommendation.png` | T-01 after the load's assessment. **Primary:** Revenue by Month (90 % relevant) and New Customers by Month (80 %). **Add-ons:** Example Proposal and Data Health. **Locked:** Top Products, "it needs at least 100 order line records. Data from Shopify, WooCommerce, Petpooja, Square POS or Loyverse." "Since the last assessment" says "Revenue by Month is unlocked: now primary" |
| 5 | `05-revenue-chart.png` | T-05: Revenue by Month, run from T-04, falls back to payments (P3-Q2). Money received by month in 2025: ₹4,91,451.00 in 12 months, December ₹63,494.00 |
| 6 | `06-proposal-approved.png` | T-05: Example Proposal at level 2, approved by the owner. The decision is stored with who made it, and the card says "Proposals are never carried out on their own"; nothing ran |

The demo found three defects, each fixed in P3-T16b with tests (ADR-0115 §6):
- T-01 spelt connectors from their IDs ("Woocommerce", "Square Pos").
- A proposal that names no record said "For 0 party records".
- T-04 opens T-05 as soon as the API accepts a run. On a busy stack the runner had not recorded it yet, and T-05 said
  "No such run" for good. T-05 now waits up to two minutes for a run just asked for, refreshing.

## Contracts changed
Four new contracts; no existing one changed, so there is no version bump:
- Tool Manifest v1 (`contracts/tool_manifest.v1.json`), ToolRunRequest v1 (`tool_run_request.v1.json`) and
  InsightResult v1 (`insight_result.v1.json`), together the ERI 1.0 (ADR-0082).
- Tool Fixture v1 (`tool_fixture.v1.json`, ADR-0109).

The CBM went to 0.13 (the tenant's `results` schema, ADR-0087) and to 0.14 (a run's log lines, ADR-0102). OpenAPI
grows:
- **control-api:** the registry, assessments and recommendation, marketplace, activation, pause and schedule, runs,
  proposal decisions and pins.
- **data-api:** runs, results, logs, artifacts, insights and proposals.

## Known issues / deferred

| Item | Detail |
|---|---|
| Staging | No staging exists. The sandbox runs under gVisor on the build server and in CI, and the Kubernetes backend is tested on a k3s there. Staging comes with deployment in P9 (P3-Q1). The build server's k3s is installed and stopped to save memory; `sudo systemctl start k3s` brings it back for `test_sandbox_k8s.py` |
| Kubernetes differences | On Kubernetes a tool's stdout and stderr are one stream, and the process cap is the node's per pod, not the run's (ADR-0114) |
| Snapshots recorded on ARM64 | The baselines come from the build server (arm64); CI compares them on x86 in the same Playwright image. Differences in anti-aliasing stay under the per-pixel threshold and the 1 % ratio; a larger difference shows in CI's report, with the actual images |
| Rules leave some amounts out | In dev and CI the mapping is the rules' draft. It maps no amount for the Zoho Books invoices, so the journey's owner adds them in D-03, as a person would. With the model, the version may carry them |
| Other currencies have no base amount | Only an amount in the base currency gets its base amount, so Revenue by Month counts rupee invoices only; pounds and dollars wait for a rate source (P2-Q1) |
| Example Proposal says its words twice | `ref.action` gives the same text as its insight's summary and as a narrative block, and T-05 draws both as given. The reference tool's output, not T-05's |
| T-05's heading is the tool's ID | A run's page shows `ref.revenue_by_month`, not the tool's name; the run's API carries no name. With the next T-05 change |
| Open questions | **P3-Q5** (a run login sees the catalogs and can connect to `postgres`) and **P3-Q6** (a run login reads every view, not only the manifest's `reads`) were to be decided with P3-T7e. P3-T7e built gVisor and the Kubernetes backend; both stay open for the founder. **P3-Q7** (percent units), **P3-Q8** (a new minor needs activating again), **P3-Q9** (an `ended` status to free a primary place) and **P3-Q10** (a sample output in the manifest) run on their documented interim answers |
| Dev stack: Object-Locked test data | The build server's stack was reset for the journey and the demo, its volumes removed each time. Objects written since stay locked for 30 days (compliance lock), so a reset removes the volumes rather than the objects |

## Go / No-Go: ☒ GO ☐ NO-GO   — signed: founder (BHASKAR2411), 2026-12-18 ("close phase 3", given in the build chat after green CI: run 50066124930 on 3577c0e; recorded by the builder)

Builder's assessment: all six acceptance criteria are met with test evidence. Two hold as P3-Q1 decided: staging is
P9's, and the gVisor and Kubernetes requirements are proven on the build server and in CI. Every test §13 asks for
exists and passes. The demo passes end to end on a fresh stack, and the 10th tool was built from the guide alone and
run with no exoskeleton change. CI found one defect the build server's runs had missed (the assessment's log line),
fixed with a test and a lint rule before GO. Open for the founder: P3-Q5 and P3-Q6, the two run-login hardening
questions, and P3-Q9.

At GO: the CI run is green (above). Staging comes with deployment in P9 (P3-Q1). P3-Q5, P3-Q6 and P3-Q9 wait for the
founder; P3-Q7, P3-Q8 and P3-Q10 run on their interim answers (`docs/OPEN_QUESTIONS.md`).
