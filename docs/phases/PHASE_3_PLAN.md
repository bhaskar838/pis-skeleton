# Phase 3 Plan — Floor 3: Engine Bay & Marketplace (rolling-chassis milestone)

Spec references: §0, §2, §7 (7.1–7.8), §8.2, §8.6, §8.8, §9 (T-01 to T-06, H-01, M-09), §10.1 (registry, assessments,
toolkit, runs), §10.2 (results, insights, action proposals), §11.1 (`tool`, `tool_version`, `toolkit_recommendation`,
`tool_activation`, `plan`, `entitlement`), §11.2 (`engine_api_v1`, `results`), §13 Phase 3, §14, §15, §17.4–17.6.
Founder rules in force: ADR-0011 (operator-owned values are panel settings), MFA always on, ADR-0012 regions,
ADR-0008 (tools run under gVisor, no egress), plan D4 of Phase 2 (no LLM on the data path: tools never reach the Model
Gateway).

**Objective:** plug the reference tools in through the Engine Runtime Interface (ERI v1), assign a toolkit (Primary,
Secondary, Locked) from the Business Profile and the DRP, run tools in a sandbox and render their results. At the end
of Phase 3 the car drives with the test motor: upload → mapping → DRP → assessment → activate → run → chart.

**Out of scope:** real billing and plans (P8: this phase stubs one plan); executing action proposals (never in the
exoskeleton); real analysis tools (the engine team's work); a smarter ML scorer (a later plug-in through the same
interface).

**Status: approved by the founder (BHASKAR2411) on 2026-12-12:** "phase 3 go", then "yes continue" to the plan with
the proposals for questions 1 and 2 (recorded with 3 and 4 as P3-Q1 to P3-Q4 in `docs/OPEN_QUESTIONS.md`).

## 1. Architecture decisions (approve or change)

| # | Decision | Why | Alternative |
|---|---|---|---|
| D1 | **Three new contracts**: `contracts/tool_manifest.v1.json`, `tool_run_request.v1.json`, `insight_result.v1.json` (§17.4–17.6), with Pydantic models in `dcs_contracts` and TS types. Every requirement and relevance path in a manifest must be a path of `drp.v1.json`; a chart block's Vega-Lite spec must fit an allowlisted subset (marks, encodings, inline `data.values` only: no URLs, no `loader`, no expressions that fetch). | §0.1: contracts are law; the ERI is what the engine team builds against. | Validation in code only |
| D2 | **Tools are OCI images in a registry**: dev and CI run a local registry (CNCF Distribution, Apache-2.0) in compose, published on 127.0.0.1 only; production uses ECR. Import is by digest. The registry reads `/dcs/manifest.json` from the image's layers over the registry API, without running the image. Control DB: `tool`, `tool_version` (§11.1). | §7.2; reading the manifest never executes tool code. | Pull and run the image to print its manifest |
| D3 | **Signed images**: cosign signatures checked on import (`cosign verify --key`), the trusted public key in the panel (Electricals); each environment makes its own key pair (`scripts/gen_env.py` in dev). Keyless (Sigstore) can come later. | §7.2; a key per environment works offline and in CI. | Keyless signing now |
| D4 | **A tool-runner worker** (queue `tools`, its own Control DB login, no Model Gateway: import-linter) runs `ToolRunWorkflow`. It never holds the container runtime: a separate **sandbox-launcher** service does, and accepts one request shape only (image digest from the registry, limits within the panel's caps, the fixed mounts). Backends behind one interface: Docker (dev, CI, build server; with gVisor's `runsc` runtime where installed) and Kubernetes Jobs with the gVisor RuntimeClass, a deny-all NetworkPolicy and a tainted node pool (staging and production, ADR-0008). | The worker that handles tenant data never gets root-equivalent socket access; ADR-0034's lesson (no privileged service for hostile code). | The worker mounts the Docker socket |
| D5 | **Sandbox shape** (§7.5): read-only root, uid 10001, no capabilities, no privilege gain, PID, CPU and memory caps, wall-clock timeout; `/dcs/in` read-only (request.json, the DRP snapshot), `/dcs/out` size-capped, `/dcs/models/<tool>/<version>` read-only (stub store). **Network: none except the tenant DB**: in Docker, a per-run internal network with no gateway whose only other member is a TCP proxy to the tenant DB; in Kubernetes, a NetworkPolicy allowing egress to the DB endpoint only. | §7.5 "deny all except tenant DB endpoint"; testable from inside the tool. | Shared tool network |
| D6 | **Ephemeral DB credentials**: per run, a LOGIN role `<db>_run_<id>` in `<db>_engine_ro` (SELECT on `engine_api_v1` only), `VALID UNTIL` now + timeout, connection limit 2, dropped when the run ends; a sweeper drops leftovers. | §7.5 step 3; the credential-lifecycle test asserts before, during and after. | One shared engine login |
| D7 | **Assessment** (§7.3): a requirements evaluator over DRP paths (`all`, `any`, `not`; `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `contains_any`, `exists`) that also returns what is missing (unlock hints); `AssignmentScorer` is a Protocol, v1 `RuleScorer` (manifest factors over the Business Profile and the DRP); statuses and top-K exactly as §7.3; explanations templated from the factors (no LLM in this phase). `toolkit_recommendation` keeps every version with the DRP and profile versions it used; T-01 shows the diff. Re-assessment on `drp.updated` (published since P2-T12), a profile edit, a tool published or retired, a plan change. | §7.3; deterministic and explainable. | An LLM ranks tools |
| D8 | **Entitlements** (§7.4): `can_run(tenant, tool, version) → allow/deny + reason`, checked by the runner before every run, cached in Redis (60 s); one stub plan (primary cap 5, add-ons free in dev) from the panel until P8 brings plans and billing; sandbox minutes per tenant counted. Activation pins a minor version; patches apply on their own; a major version needs re-activation. | §7.2, §7.4, §15 cost guards. | Plans table now |
| D9 | **Results in the tenant DB**: schema `results` (`tool_run`, `insight`, `artifact`, `action_proposal`, `action_decision`), a tenant migration; artifacts (Parquet ≤ 200 MB) in the tenant's S3 prefix. data-api reads them; decisions on action proposals go through control-api and a workflow (control-api never opens a tenant DB, as for mapping decisions). Proposals are stored and decided, **never executed**. | §7.6, §11.2. | Results in the Control DB |
| D10 | **Rendering**: one renderer per InsightResult block type (§7.6); charts through vega-embed (BSD-3) with the server-validated allowlisted spec, Markdown sanitised (remark + rehype-sanitize, MIT); evidence links deep-link to D-07. Visual regression snapshots (Playwright) for every block type. | §7.6; acceptance criterion 2. | Free-form HTML from tools |
| D11 | **Schedules**: a Temporal Schedule per activation (the manifest's `schedule_default`, editable in T-04; pause and resume), tenant-scoped IDs. | §7.5 "Scheduler", T-04. | Cron in a worker |
| D12 | **Tool SDK and CLI**: `packages/py/dcs_tool_sdk` (`run(handler)`, `ctx.db` read-only, `ctx.params`, `ctx.drp`, `ctx.progress()`, `ctx.emit()`, exit codes 0 / 10 / 20) and `dcs-tool` (`validate`, `run --fixture tenant_a` against a fixture tenant DB built from the corpus, `contract-test`: the same suite the registry runs on import). Reference tools live in `engine/reference_tools/` on one base image. | §7.7, §7.8; the engine team's whole interface. | Per-tool boilerplate |

New ADRs (numbers from 0082): the ERI contracts; the tool registry and signatures; the tool runner and sandbox launcher
(amends ADR-0008 for dev and CI); ephemeral engine credentials; assessment and the RuleScorer; entitlements before P8;
results and action proposals; the insight renderer.
New contracts: `contracts/tool_manifest.v1.json`, `contracts/tool_run_request.v1.json`, `contracts/insight_result.v1.json`.

## 2. Control-panel settings this phase adds (ADR-0011)

Engine bay: τ_relevant (0.35) and τ_primary (0.70); primary tool cap of the stub plan (5) and add-ons free (on in dev)
until P8; default compute (2 vCPU, 4 GiB, 15 min) and the caps a manifest may ask for; `/dcs/out` size cap; artifact
cap (200 MB); entitlement cache lifetime (60 s); sandbox minutes per tenant per month; retries cap; run log retention.
Electricals: the trusted cosign public key. Deployment-owned (listed read-only): the registry address, the sandbox
backend (Docker or Kubernetes), the runtime (`runsc`), the Kubernetes namespace, RuntimeClass and node pool.

## 3. Tasks (each ≤ 1 day)

As in Phases 1 and 2, milestone A is a thin vertical slice; B to D widen it. One commit per task after the full gate;
a report at each milestone end. Tasks may split while building (Phase 2's 16 grew to 49), never merge silently.

| ID | Task | Main files | Status |
|---|---|---|---|
| **A — vertical slice: one tool runs and its chart shows** |||||
| P3-T1 | Contracts: Tool Manifest, ToolRunRequest, InsightResult v1 (JSON Schemas, Pydantic, TS); DRP-path check; Vega-Lite allowlist validator. *Built (ADR-0082): strict schemas with an example each (`contracts/examples/`); requirements over DRP paths (`drp_path_types`) with `all`, `any` and `not`; the chart allowlist in the schema itself; evidence as IDs or a bound filter instead of `ids_query`; TypedDicts, as the other contracts, instead of Pydantic; the TS types move to the renderer (P3-T8a)* | `contracts/`, `dcs_contracts/` | ✅ 2026-12-12 |
| P3-T3a | `dcs_tool_sdk`: `run(handler)`, `ctx`, progress lines, `emit`, exit codes; the base tool image. *Built (ADR-0083): `@run` marks the handler and `python -m dcs_tool_sdk <module>` runs it; one result file, `/dcs/out/result.json`; `print` goes to stderr and failures are logged by type and place only; the ERI's paths, exit codes and a strict stdout-line parser in `dcs_contracts`; a sandbox harness (`dcs_tool_sdk.testing`) and block builders; import-linter keeps the SDK on the contracts alone* | `packages/py/dcs_tool_sdk/`, `infra/docker/tool.Dockerfile` | ✅ 2026-12-12 |
| P3-T4a | First reference tools: `ref.echo`, `ref.revenue_by_month`, built as images with their manifests. *Built (ADR-0084): one `ref_tools` package (a module and a manifest per tool, dev dependency only) and one Dockerfile with `TOOL` as a build argument; revenue from invoices, else payments received (question 2), by calendar month in the base currency; `smoke.sh` runs an image as the sandbox will, in CI* | `engine/reference_tools/` | ✅ 2026-12-12 |
| P3-T2a | Registry: Control migration (`tool`, `tool_version`), local OCI registry in compose, import by digest (manifest from the layers, schema, ERI version, DRP paths), `POST /v1/registry/tools`, `GET /v1/registry/tools[/{id}]`. *Built (ADR-0085): `oci.read_image` reads the manifest from the layers top down over the Distribution API (indexes, whiteouts, every blob hashed, sizes capped); a version never changes (same digest 200, another image 409); platform tables every scope reads and only staff write; staff routes under `/v1/admin/registry/tools` (§10.1's `/v1/registry/tools` is the organisations' read, with P3-T9b); `tool_registry.py`, as `registry.py` is the raw-data registry; `make tools` pushes the reference tools to compose's `registry:2`* | `control_api/tool_registry.py`, `control_api/oci.py`, `docker-compose.yml` | ✅ 2026-12-12 |
| P3-T7a | Sandbox launcher service: Docker backend, the D5 shape, per-run internal network and DB proxy, limits, timeout kill, cleanup; refuses any other request. *Built (ADR-0086): a `RunSpec` with no other fields, checked against the launcher's ceilings, the ToolRunRequest and a DB host allowlist; per run, size-capped tmpfs volumes held by a stdlib sidecar that also relays the one DB port as `db` and says `ready` before the tool starts; the model store's stub (`/dcs/models/<id>/<version>`, empty, read-only); events as NDJSON, `/dcs/out` as a tar, removal on failure, disconnect or sweep. In compose: uid 0 with no capabilities, no network, read-only, its socket for the tool runner only. A hostile tool on a real daemon proves every denial* | `services/sandbox_launcher/` | ✅ 2026-12-12 |
| P3-T7b1 | Ephemeral credentials and the results schema: the login that makes run logins, each run's own login (grant, revoke, sweep), tenant migration `results` *Built (ADR-0087): `dcs_engine_runs` (CREATEROLE, every tenant's `engine_ro` WITH ADMIN OPTION but neither INHERIT nor SET, no CONNECT on any tenant database), made by bootstrap and granted each new tenant's role by provisioning; a run's login `<tenant>_run_<key>` inherits `engine_ro` without SET, two connections, VALID UNTIL the deadline, a SCRAM verifier only; revoke and a sweep of expired logins; deprovisioning drops leftovers. Tenant schema 0014 (CBM 0.13): `tool_run`, `insight`, `artifact`, `action_proposal`, `action_decision` (append-only), written as `rw`, read as `ro`, nothing for `engine_ro`. Lifecycle and grant tests against real Postgres* | `services/tool_runner/`, `dcs_cbm/migrations/`, `control_api/bootstrap.py` | ✅ 2026-12-12 |
| P3-T7b2a | Tool runner (queue `tools`): `ToolRunWorkflow` (request, run login, launch, read and validate `/dcs/out`, store, revoke), the launcher client, its Control DB login and the sweep *Built (ADR-0088): `tools.prepare` records the run once, refusing a manifest that asks for more than the Engine bay's caps (five panel settings) and parameters that break `params_schema`; `tools.attempt` grants the run's login only when the manifest reads a view, sends the RunSpec, keeps progress, reads `/dcs/out` (regular files only, capped, hashed in chunks) and checks the result against the contract, the run and the manifest, then always removes the sandbox and drops the login, and stores insights, artifacts and proposals in one transaction; nine reason codes, three of them retried as attempts, the launcher busy or away retried by Temporal; `tools.abandon` so no row stays running; Control DB login `dcs_control_tools` (migration 0014); tested against real Postgres with a fake launcher, the workflow on Temporal's time-skipping server* | `services/tool_runner/` | ✅ 2026-12-12 |
| P3-T7b2b | The tool runner in compose: its service and image, the launcher's socket, `make tools` pushing the reference tools, and a run end to end on the build server with the real launcher and `ref.echo`, `ref.revenue_by_month` *Built (ADR-0088 §7): compose's `tool-runner` as `dcs` with group 10001 (the launcher's socket only), no Docker socket, no port; `test_runs_docker.py` builds and pushes the reference tools with `push_tools.sh`, imports them by digest through control-api, and runs them through the real launcher on Docker against a real tenant database: revenue from seeded invoices through the run's own login, "needs more data" without them, echo without a database, nothing left after each run; an image check of the runner reaching the launcher's socket on the build server; the first real run found Docker copying the tool image's root-owned `/dcs/out` into the run's volume, so the launcher now mounts every volume `NoCopy` (ADR-0086 amended) and the hostile test plants a file there* | `docker-compose.yml`, `services/tool_runner/`, `services/sandbox_launcher/` | ✅ 2026-12-12 |
| P3-T8a1 | Runs and results APIs (`POST /v1/tools/{id}/runs`, `GET /v1/tools/{id}/runs`, `GET /v1/results/runs/{runId}`); isolation tests *Built (ADR-0089): control-api starts `ToolRunWorkflow` (`wf:tool-run:<tenant>:<run ID>`) for the caller's organisation and answers 202, after choosing the version (named, else the newest published, else the newest imported; pre-releases only when named) and checking the parameters with the contract's `params_errors` (pointers and rules, never values); idempotent with a key, audited; data-api serves the run list (moved from control-api: the runs live in the tenant's database) and one run with its insights, artifacts and proposals; the TS client regenerated* | `data_api/`, `control_api/` | ✅ 2026-12-12 |
| P3-T8a2 | T-05 rendering kpi, timeseries, chart and narrative *Built (ADR-0090): the run's page with its status in words, progress while it runs (refreshed every 3 s), the reason for a failure, the tool's message when it needs data, parameters, kept files and proposals, and the tool's last ten runs; kpi with its delta, timeseries as a line with its figures as a table, a tool's chart with inline data only through vega-embed in interpreter mode (no `unsafe-eval`, a loader that loads nothing), narrative through react-markdown and rehype-sanitize (no HTML, no images, in-app links only); other block types say they come later; `percent` read as a share (P3-Q7)* | `apps/web/.../toolkit/tools/`, `apps/web/components/insights/` | ✅ 2026-12-13 |
| **B — assessment, entitlements, the toolkit pages** |||||
| P3-T5a | Requirements evaluator with unlock hints; `AssignmentScorer` Protocol and `RuleScorer`; statuses and top-K (§7.3); templated explanations; table-driven tests. *Built (ADR-0091): a pure package (import-linter: no model, no I/O); a missing or null path fails every test but `exists: false`; what a failing requirement lacks as needs, each met by any of its gaps, and per need the connectors the manifest names; `rule@1` sums the base and the factors that hold, clamped and rounded; relevance first, then eligibility, then primary candidates (core by `core_for_industries`) cut to the plan's cap by relevance and tool ID; explanations from templates that name the manifest's values, the profile's titles and the DRP's counts, never the tenant's strings* | `services/control_api/src/control_api/assessment/` | ✅ 2026-12-13 |
| P3-T5b1 | `AssessmentWorkflow`: recommendation versions and diff; `POST /v1/assessments`, `GET /v1/toolkit/recommendation`. *Built (ADR-0092): one workflow per tenant on the control worker, the only one with tenant credentials, asked by signal-with-start, so requests during a round make one more round and none is lost; it continues as new after 50 rounds with what it was asked; each active tool's newest published version, else newest imported, never a pre-release; the panel's thresholds and primary cap; versions in `toolkit_recommendation` (Control migration 0015, append-only, org-scoped), a new one only when the items, settings or scorer change; a gap keeps its value only when it is a number or a boolean; the diff by tool ID: added, removed, unlocked, locked, changed* | `control_api/toolkit.py`, `control_api/routers/toolkit.py`, `control_api/workflows/` | ✅ 2026-12-13 |
| P3-T5b2 | Assessment triggers: a load or replay that writes a new DRP (an activity on queue `control`, durable, not `drp.updated`), a Business Profile edit, a tool imported, published or retired, a change to the panel's assessment settings or the plan. *Built (ADR-0092 §6): loads and replays return `drp_written`, and the workflow then asks through `assessment.request` on the control worker (a failure there never fails the load); a profile edit asks for the organisation's; a tool import and the three panel settings ask `AssessAllWorkflow`, which asks for every active organisation's; routes ask after they commit and log when Temporal cannot be reached; publish and retire wait for P3-T2b, plans for P3-T6* | `control_api/toolkit.py`, `transform_worker/workflows.py` | ✅ 2026-12-13 |
| P3-T6a | Activation: `POST /v1/toolkit/activate`, `tool_activation`, version pinning, the stub plan's primary cap and free add-ons from the panel. *Built (ADR-0093): Control migration 0016; the tier follows the latest recommendation (primary → `PRIMARY` within the panel's cap, secondary → `ADDON` while `engine_bay.addons_free`, which follows the environment when unset); locked and not relevant tools refused; the pin is the minor the recommendation assessed, runs take its newest release, and a new minor or major is taken by activating again (P3-Q8); activations serialised per organisation, audited as `tool.activated`, never deleted (P3-Q9); `GET /v1/toolkit/activations`; both routes attacked by the isolation suite* | `control_api/activation.py` | ✅ 2026-12-13 |
| P3-T6b | Entitlements: `can_run` with reasons (not activated, paused, outside the pin, minutes spent), a 60 s Redis cache cleared when an activation changes, the runner's check in `tools.prepare`, a run without a version takes the pinned release, sandbox minutes per tenant | `control_api/entitlements.py`, `tool_runner/` | |
| P3-T9a | T-01 toolkit recommendation: Primary / Secondary / Locked, why, unlock hints linking to the right source, activate, diff since the last assessment | `apps/web/app/(app)/toolkit/recommendation/` | |
| P3-T9b | T-02 marketplace (categories, eligibility badge, price, search) and T-03 tool detail (requirements against your readiness ✓/✗, sample output, version, activate) | `apps/web/app/(app)/toolkit/` | |
| P3-T9c | T-04 my tools: active tools, schedule, last run, run now, pause, a parameters form from `params_schema` | `apps/web/app/(app)/toolkit/mine/` | |
| **C — the whole socket** |||||
| P3-T4b | The other reference tools (`ref.data_health`, `ref.customer_count`, `ref.top_products`, `ref.fail`, `ref.slow`, `ref.insufficient`, `ref.action`); failure paths: retries per manifest, timeout, "needs more data", invalid params | `engine/reference_tools/`, `tool_runner/` | |
| P3-T4c | Northwind's data for the demo (question 2): what the toolkit needs from the members and payments | `dcs_cbm/templates/`, `mapping_worker/` | |
| P3-T7c | Progress and log streaming (stdout lines → run progress, realtime events, admin logs); artifacts to S3; the stub model mount | `tool_runner/`, `realtime_gw/` | |
| P3-T7d | Schedules: a Temporal Schedule per activation, edit, pause and resume; sandbox-minute quota enforced | `tool_runner/`, `control_api/` | |
| P3-T8b | Insight renderer, every block type (kpi_group, table, bar/line/area/scatter, segment_list, forecast, anomaly_list, recommendation, action_proposal); evidence links to D-07; visual regression snapshots | `apps/web/components/insights/` | |
| P3-T8c | Action proposals: store, approve / reject / comment by governance level (level 4 needs two approvers), audited, never executed; T-06 insights feed (filters, pins, internal share link) | `control_api/`, `apps/web/app/(app)/insights/` | |
| P3-T2b | Registry, complete: cosign verification, contract test on import (in the sandbox against a fixture tenant), rollout and retire; M-09 admin page (import, manifest, contract-test result, thresholds) | `control_api/registry.py`, `apps/admin/app/tools/` | |
| P3-T3b | `dcs-tool` CLI: `validate`, `run --fixture` (local harness with a corpus-built fixture tenant), `contract-test` | `packages/py/dcs_tool_sdk/cli.py` | |
| P3-T9d | H-01 full: pipeline health strip, freshness, DQ score, "Needs your attention", toolkit summary, latest insights | `apps/web/app/(app)/page.tsx` | |
| **D — security, gVisor, gate** |||||
| P3-T7e | gVisor: `runsc` as the Docker runtime on the build server and in CI; the Kubernetes Job backend (RuntimeClass, NetworkPolicy, node pool) tested on k3s (question 1) | `sandbox_launcher/k8s.py`, `.github/workflows/ci.yml` | |
| P3-T14 | Sandbox security suite: egress, writes outside `/dcs/out`, reading `core` instead of the views, fork bomb, memory bomb, oversized output, path tricks in artifacts: each blocked or killed and asserted; credential lifecycle (before, during, after) | `tests/security/test_tool_sandbox.py` | |
| P3-T15 | Contract tests for every reference tool and a broken one; assignment table tests (profile, DRP) → expected sets, cap overflow, unlock hints; isolation for every new route | `tests/`, `tests/isolation/` | |
| P3-T10 | `engine/README.md`: build, test and submit a tool; a 10th tool built only from the guide, imported, assigned, activated and run with no exoskeleton change (gate proof) | `engine/README.md`, `engine/gate_tool/` | |
| P3-T16 | E2E (fresh tenant: upload corpus files → mapping → DRP → assessment → activate → run → revenue chart), demo script, ADRs, PROGRESS, gate report | `tests/e2e/specs/phase3.spec.ts`, `docs/` | |

27 tasks: A 7, B 6, C 9, D 5.

## 4. Tests required (from §13 Phase 3)
- Contract: every reference tool passes `dcs-tool contract-test`; a tool with an invalid manifest or output is rejected
  with clear errors
- Sandbox security: network egress, a write outside `/dcs/out`, reading `core` directly (not the views), a fork bomb:
  blocked or killed, each asserted
- Assignment: table-driven (profile, DRP) fixtures → expected Primary / Secondary / Locked sets; cap overflow →
  Secondary; unlock hints are correct
- Failure paths: `ref.fail` (retries, then failed), `ref.slow` (timeout), `ref.insufficient` ("needs more data")
- Credential lifecycle: the engine DB user exists only during the run (asserted before, during and after)
- Isolation: every new control-api and data-api route classified and attacked with another tenant's IDs
- E2E: from a fresh tenant: upload corpus files → mapping → DRP → assessment → activate toolkit → run → revenue chart

## 5. Acceptance criteria
- [ ] A new tool image (with no exoskeleton code changes) can be imported, assigned, activated and run: proven by
      building a 10th dummy tool during the gate
- [ ] All InsightResult block types render correctly (visual regression snapshots)
- [ ] Assessment re-runs automatically when the DRP changes, and T-01 shows a diff
- [ ] The sandbox has no egress (verified with a network test) and runs under gVisor in staging (question 1)
- [ ] Rolling chassis demo passes end-to-end on staging (question 1)
- [ ] Every operator-owned value introduced is a panel setting or listed as deployment-owned (ADR-0011)

**Demo:** "Northwind Fitness" → the toolkit shows `ref.revenue_by_month` and `ref.customer_count` as Primary,
`ref.top_products` as Locked ("connect your POS / sales data"). Run it → chart. Approve a `ref.action` proposal
(level 2) → stored, not executed.

## 6. Risks and questions for the founder
1. **Staging does not exist yet.** Two criteria say "on staging" (EKS or k3s on EC2 in ap-south-1 with a gVisor node
   pool, §15). Proposal: gVisor (`runsc`, which supports ARM) as the Docker runtime on the build server and in CI, so
   every tool run there is under gVisor; the Kubernetes Job backend tested on a k3s on the build server (free); the
   demo on the build server; the full staging environment, with deployment, in P9. The other way: a staging k3s on
   one EC2 instance in Mumbai now, paid from the AWS credits (I would price it first).
2. **Northwind's data does not fit the demo as written.** Its files hold members, check-ins, leads and Razorpay
   payments: no invoices, and P2 maps members to person and membership without a party, so `ref.revenue_by_month`
   (invoices) and `ref.customer_count` (parties) would be Locked for it. Proposal (P3-T4c): members also create a
   party each (the "party + person + membership" P2's demo asked for), and `ref.revenue_by_month` reads invoices, or
   payments when a business has no invoices. The other way: keep the tools as written and run the demo on Arjun
   Traders, whose Tally books have invoices.
3. **Signing keys:** one cosign key pair per environment, the public key in the panel; Sigstore keyless signing later.
   Approve?
4. **Plans before P8:** one stub plan in the panel (primary cap 5, add-ons free in dev); P8 replaces it with real
   plans and billing. Approve?
5. **Visual snapshots differ by platform** (the build server is ARM, CI is x86, fonts render differently): snapshots
   are kept per platform, both checked.
6. **Size:** the SPEC estimates three weeks; I will build milestone by milestone (A → D) with a report at each end,
   as in Phases 1 and 2.
