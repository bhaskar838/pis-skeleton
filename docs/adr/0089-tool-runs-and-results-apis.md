# ADR-0089: Starting a tool run, and reading runs and their results
- Status: Accepted (P3-T8a1). Amended by ADR-0094 (P3-T6b): a run needs the tool in the organisation's toolkit,
  takes the pinned minor's newest release when no version is named, and never runs a pre-release. Amended by ADR-0112
  (P3-T2b2b): only a published version runs
- Date: 2026-12-12
- Spec references: §7.6, §10.1, §10.2, §12; Phase 3 plan P3-T8a

## Context
The tool runner (ADR-0088) runs one version of a tool for one tenant when someone starts `ToolRunWorkflow`, and keeps
the run and its results in the tenant's `results` schema (ADR-0087). Nothing starts it yet, and nothing reads what it
keeps. SPEC §10.1 puts `POST /v1/tools/{id}/runs` and `GET /v1/tools/{id}/runs` on control-api and §10.2 puts
`GET /v1/results/runs/{runId}` on data-api. control-api never opens a tenant database: its replays, mapping decisions
and help requests go through workers for that reason (ADR-0063, ADR-0074).

## Decision

### 1. control-api starts a run: `POST /v1/tools/{tool_id}/runs`
The route takes `tools:run` (owner, admin, analyst) and a body `{version?, params}`. It answers 202 with
`{run_id, tool_id, version, status: "queued"}` and does not wait. In one Control DB transaction it:

1. **chooses the version.** It takes the one named. With none named, it takes the newest published version, else the
   newest imported one. Pre-releases run only when named. Until P3-T2b publishes versions and P3-T6 checks
   entitlements and activations, `imported` and `published` versions may run. An unknown tool, an unknown version
   and one that may not run all answer 404.
2. **checks the parameters** against the manifest's `params_schema`, through the contract's own
   `dcs_contracts.tool_manifest.params_errors`, at most 16 KiB. A refusal is 422 `invalid-params` with `errors`:
   JSON pointers into the request body and the rule each breaks (`/params/months: minimum`). It never includes a
   value. The registry admits only schemas that are schemas (ADR-0085). One that still cannot be used, such as a
   `$ref` to nothing, refuses every run, here and in the runner.
3. **records who asked** in the organisation's audit chain (`tool.run_requested`: the version, the run ID, the
   trigger).
4. **starts `ToolRunWorkflow`** on queue `tools`. The input carries the organisation, tenant and person of the
   caller's membership, never the body's. The workflow is named `wf:tool-run:<tenant>:<run ID>` (SPEC §12). It
   starts inside the transaction, so a workflow that cannot start leaves no audit row and no stored answer.

An `Idempotency-Key` makes the run ID a UUIDv5 of the organisation, the tool and the key, and stores the answer. The
same key returns the same run, started once. A start retried after its commit failed finds the workflow already
started, and the client treats that as done. Without a key, every request is its own run.

### 2. data-api reads runs and results
- `GET /v1/tools/{tool_id}/runs` (`tools:run`): the organisation's runs of a tool, newest first, with the cursor the
  other lists use. Each item has status, reason code, attempt, progress, result status, trigger, who asked, times and
  seconds.
- `GET /v1/results/runs/{tool_run_id}` (`insights:read`, which viewers and data managers also have): one run with its
  parameters, limits, image digest, DRP snapshot, exit code and the tool's message, and the insights (in the tool's
  order), artifacts and action proposals it kept. The path parameter is named apart from a source's sync runs
  (`/v1/sources/{source_id}/runs/{run_id}`). The URL is SPEC's.

Both read `results` as `<tenant>_ro` through `TenantDep`, like every data-api route. data-api never writes. The run
list moves from control-api (SPEC §10.1) to data-api, because the runs live in the tenant's database.

Insights, progress messages and result messages are the tool's own words. They are served as data: the T-05 page
renders them as text or through the InsightResult renderer (ADR-0082), never as HTML.

### 3. Isolation
- The isolation suite classifies the three routes. `tool_id` selects what to list, not whose object to read.
- B's run of the same tool is seeded, and its insight's title holds the word the leak checks look for.
- A dedicated test imports a tool and starts it as A. The workflow input carries A's organisation and tenant. A run
  claimed under B's organisation starts nothing (404). A's list never holds B's run.

## Alternatives considered
- **control-api reads the runs through a worker, as a mapping decision does.** Every page view would become a
  workflow, for data that data-api can read as `ro` directly.
- **The run ID as the workflow ID.** It is unique enough, but SPEC §12 names every workflow
  `wf:<kind>:<tenant>:<key>`. Operators search Temporal by that name.
- **The API waits for the run.** Runs take minutes. The page follows the run's row instead.

## Consequences
- SPEC §10.1's `GET /v1/tools/{id}/runs` is served by data-api (a deviation, noted in the milestone report).
- Who may run which tool is the registry's status only, until entitlements and activations (P3-T6).
- The T-05 page (P3-T8a2) reads both data-api routes through the generated client, which this task regenerates.
