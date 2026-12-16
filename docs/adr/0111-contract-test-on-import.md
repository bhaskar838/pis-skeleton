# ADR-0111: The contract test on import
- Status: Accepted (P3-T2b2a). Amended by ADR-0112 (P3-T2b2b): an imported version is offered to no one, so a
  rejection no longer asks for assessments or schedules. Builds on ADR-0109 (the suite and the fixture tenants), ADR-0110 (signed images),
  ADR-0085 (the registry), ADR-0086 (the sandbox launcher), ADR-0087 (run logins), ADR-0088 (`ToolRunWorkflow`).
  P3-T2b2b adds publishing (rollout); P3-T2b3 the M-09 page that shows the report
- Date: 2026-12-16
- Spec references: §7.8 ("`dcs-tool contract-test`: the same suite the registry runs on import. The engine team must
  pass this before handing over a tool"); P3-T2 ("contract test run"); M-09 ("contract-test result"); §14.5 (the
  fixture tenant from the Messy Data Corpus); Phase 3 plan P3-T2b ("in the sandbox against a fixture tenant")

## Context
ADR-0109 put the contract-test suite (`dcs_contracts.contract_test`) and the fixture tenants (`empty`, `tenant_a`) in
the contracts, so the engine team's `dcs-tool contract-test` and the registry judge a tool the same way. Until now
only the developer's machine ran it. An imported version could run for organisations without the registry ever
having seen it run.

The suite has a static part (the manifest against the contract, the CBM and the ERI) and runs: one against each
fixture with the default params, and one with params outside `params_schema`, which must exit 20. On a developer's
machine the runs are local processes and the fixture is a scratch database on their Postgres. On import the runs must
happen where real runs happen: the sandbox, through the launcher, under this deployment's caps.

## Decision

### 1. Each import starts a contract test
Once an import that created a version has committed, the route starts `ContractTestWorkflow` on queue `tools`, with
the ID `wf:contract-test:<tool>@<version>`. A known digest imported again starts nothing. When Temporal cannot be
reached, the route logs it and the import stands: the version stays `imported` without a report (P3-T2b2b can start
the test again).

### 2. The workflow
1. `tools.contract_cases` (tool runner) reads the version and checks its manifest with `check_manifest`, against the
   CBM this release carries. The import checked it already; the report says so again. A broken manifest skips the
   runs. Otherwise the cases to run are `run_cases(manifest)`.
2. `contract.fixtures` (control worker, queue `control`) makes sure each fixture's database exists (§3).
3. `tools.contract_case` (tool runner) runs and judges one case at a time, as an attempt of `ToolRunWorkflow` runs:
   - the manifest's timeout plus the attempt's margin;
   - heartbeats;
   - the attempt's retry policy. A launcher that failed or was busy means a new run ID and a new sandbox.
4. `contract.record` (control worker) keeps the report (§5).

A case that never gets through after its retries fails the workflow, and no report is kept. The version then stays
`imported` without a report, exactly as when the workflow never started.

### 3. The fixture tenants on the cluster
Each fixture becomes a database on the tenants' cluster. Its name is the fixture's tenant ID: `t_fx` and the first
eight hex digits of the SHA-256 of the fixture file. That fits ERI 1.0's `^t_[a-z0-9]{10}$`, so the ToolRunRequest is
the same as any run's.

The database holds:
- `engine_api_v1`, with one table per view, with the fixture's columns and types;
- the fixture's rows, loaded with `jsonb_populate_recordset`, so Postgres reads each value with its column's type.

Who can reach it:
- `<tenant>_engine_ro` (NOLOGIN, NOINHERIT) may connect and read `engine_api_v1`, and nothing else;
- `PUBLIC` has no right on the database or on `public`;
- `dcs_engine_runs` holds the role WITH ADMIN OPTION but neither INHERIT nor SET, as provisioning grants a tenant's.

So a contract-test run gets its own login from `credentials.RunLogins` exactly as any run does (ADR-0087). The launcher
relays the same one port, and a tool reads `engine_api_v1.<view>` as it would in a tenant. It cannot tell a table from
a view, since it may only `SELECT`.

`ensure` (in `control_api.contract_tests`) works under a cluster-wide advisory lock:
- it builds a missing database under `<name>_build`, then renames it, so a database that exists is whole;
- it drops `t_fx` databases and their roles that no fixture names any more, and half-built ones.

A fixture rebuilt after a change to the CBM or the corpus has a new hash, so it gets a new database and the old one
goes. Data never goes stale under the same name.

The control worker does this because it holds the cluster's admin login and the tool runner never does.

The fixture tenants are not organisations. They have no `org` row, no keys, no `results` schema and no Control DB
record. Their data is the corpus's synthetic Northwind Fitness, or nothing at all.

### 4. One case
`tools.contract_case` builds the ToolRunRequest:
- a run ID of its own;
- the fixture's tenant ID;
- the case's params;
- the fixture's DRP, with a `drp_snapshot_version` hashed from it;
- the fixtures' locale (India);
- the trigger `contract_test`.

It sends the RunSpec over the launcher's socket, as `tools.attempt` does:
- the image by digest;
- the limits the panel's Engine bay caps allow;
- a run login only when the manifest reads views.

From what comes back, the activity collects:
- from the launcher's events: the protocol lines, the exit code, whether it timed out, and how many other stdout lines
  there were;
- from `/dcs/out`: the result file and the names of every file (`outputs.Out.names`, capped).

`judge` decides, the same function `dcs-tool contract-test` calls. Whatever happens, the sandbox is removed and then
the login is dropped.

Two things only a deployment can decide break the contract outright, without a run:
- a `compute` above the Engine bay caps (a real run is refused rather than cut down; ADR-0088);
- a RunSpec the launcher refuses (its rules, `path: rule`, no values).

A contract-test run is not a tool run. Nothing goes to `results.tool_run`, nothing counts as anyone's sandbox minutes,
and nothing the tool printed is logged. Only the judge's words and the few lines the suite keeps (clipped; ADR-0109)
reach the report.

### 5. The report
`contract.record` keeps the report in `tool_version.contract_test` (`dcs_contracts.contract_test.report`: the suite
and ERI versions, the tool, whether it passed, each case).

It is audited in the platform chain as `tool.contract_tested`. The details are the tool, the version, the `outcome`
(`passed` or `failed`: the audit redacts any key with "pass" in it), which cases broke and the status that followed.

A version that fails while `imported` becomes `rejected`. It never runs and is never assessed (both read only
`imported` and `published`). So every organisation's assessment and schedules are asked again (ADR-0092 §6,
ADR-0103).

A report never changes a version that was published or retired meanwhile, but it is kept with it.

## Consequences
- What runs for organisations has now run in this deployment's sandbox. A tool that passes `dcs-tool contract-test`
  locally passes here unless this deployment's caps or launcher rules refuse it, and the report then says which.
- Until P3-T2b2b, an `imported` version that passed is offered and runs as before. Publishing it, and keeping
  unpublished versions out of organisations' toolkits, is that task's.
- The fixture databases cost a few MB on the tenants' cluster, built once per fixture file.
- Fixtures are synthetic, so a report's clipped lines carry no customer data. A future fixture built from real data
  would have to change that.
