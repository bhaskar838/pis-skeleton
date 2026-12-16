# ADR-0109: The `dcs-tool` CLI, fixture tenants and the contract test
- Status: Accepted (P3-T3b1; §5 P3-T3b2). Builds on ADR-0082 (the ERI v1 contracts), ADR-0083 (the Tool SDK),
  ADR-0087 (a run's login), ADR-0088 (the runner's outcomes), ADR-0081 (the corpus's acceptance). P3-T2b runs the
  same suite on import
- Date: 2026-12-16
- Spec references: §7.8 ("`dcs-tool validate manifest.json`, `dcs-tool run --fixture tenant_a`: a local harness that
  spins up a fixture tenant DB from the Messy Data Corpus"; "`dcs-tool contract-test`: the same suite the registry
  runs on import"); §16 Phase 3 exit criteria (every reference tool passes; an invalid manifest or output is rejected
  with clear errors); Phase 3 plan D12, P3-T3b

## Context
The engine team builds a tool against the SDK and hands over an image. Before that, they need three things on their
own machine:

- a check of the manifest against this release's contract, CBM and ERI;
- a way to run the tool against something shaped like a real tenant;
- the test the registry will apply when the image is imported.

The CLI goes with the SDK, which stands on the contracts alone (import-linter D12). So it cannot use the CBM package,
the pipeline or the container runtime. The registry's side (P3-T2b) runs in the tool runner, which may not import
the SDK. Whatever both run must therefore live in `dcs_contracts`.

## Decision

### 1. Fixture tenants are a contract: Tool Fixture v1
`contracts/tool_fixture.v1.json` (`dcs_contracts.tool_fixture`) is one tenant as a tool sees it:

- every `engine_api_v1` view, with its columns and Postgres types in order;
- the rows of the views that have any;
- the tenant's DRP v1.

The CBM's entities are the DRP's. Values are JSON:

- null, booleans and whole numbers as they are;
- objects and arrays for `jsonb`;
- every other type as a string in Postgres's text form (bytea as `\x` and hex digits).

Two rules keep a fixture safe to load: names must be identifiers, and types must come from an allowlist. So a fixture
file from anywhere cannot inject SQL. `fixture_errors` also checks:

- rows belong to a view and are as long as it;
- no view has the same column twice;
- the DRP keeps to its own contract and has the fixture's CBM version.

The fixtures this release ships live in `dcs_contracts/fixtures/`, so the CLI and the registry read the same files.

- **`empty`**: every view with no rows, and the DRP of an empty tenant. The CBM alone decides it.
  `tests/tool_fixtures` builds it from the schema lock and compares it with the file; `DCS_UPDATE_GOLDEN=1` rewrites
  it after a CBM change. Every shipped fixture must have exactly this release's views.
- **`tenant_a`** (P3-T3b2): Northwind Fitness from the Messy Data Corpus, loaded by the real pipeline (§5).

Every shipped fixture names the tenant `t_fixture000`, as do the requests the CLI writes.

### 2. The suite lives in the contracts: `dcs_contracts.contract_test`
It tests the Engine Runtime Interface, not the tool's answers. The cases are:

1. **`manifest`**: Tool Manifest v1, the CBM (the fixture's views and the DRP's entities) and ERI 1.0. When it fails,
   nothing runs.
2. **One run per fixture in `FIXTURES`**: the default params (`{}`, which the SDK fills from `params_schema`) and the
   fixture's DRP.
3. **`params`**: params that break `params_schema`, when `invalid_params` can make some. It tries a property given a
   value of another JSON type, then a property the schema does not allow.

`judge` decides each run from a `RunOutcome`: the exit code (or stopped at the timeout), stdout's protocol lines and
how many other lines it had, the result file and every file under `out/`. A run **breaks the contract** when:

- a stdout line is not a protocol line;
- it exits 0 without a result that keeps to InsightResult v1 for its run, tool and outputs, with status `ok` or
  `partial`, and with every artifact it names;
- it exits 10 without a result that says what is missing;
- it exits 20 with the default params (a scheduled run uses them, ADR-0103), or anything but 20 in the `params` case;
- after exit 0 or 10, `/dcs/out` holds files the result does not name;
- it exits 1 because the SDK refused what the handler emitted.

On the last point: the SDK checks a result before it writes one (ADR-0083). An invalid output therefore shows up as
the SDK's error lines and exit 1, never as a bad file. Those lines start with `REFUSED_RESULT` (`result: ` and the
JSON path and rule), or are `NO_RESULT` when the handler emitted nothing. Both markers now live in
`dcs_contracts.tool_run_request`, and the SDK writes them from there.

Any other exit 1, and a run stopped at its timeout, **keep the contract**. They are the ERI's failure paths, which
the runner retries as the manifest says. That is how `ref.fail` and `ref.slow` pass, as §16 requires.

Each case reports its outcome in the runner's words (`succeeded`, `needs_data`, `invalid_params`, `failed`,
`timed_out`, or `checked`, `broken`, `skipped`), with notes. The notes give the retry policy and up to three of the
tool's error lines, or its "needs more data" message, clipped to 200 characters. Errors are JSON paths and rules, or
counts; never a value.

The report (`ContractReport`: suite 1.0, ERI 1.0, the tool, passed, cases) is what P3-T2b stores in
`tool_version.contract_test` and M-09 shows.

### 3. The CLI: `dcs-tool` (`dcs_tool_sdk.cli`, console script)
- **`validate [manifest.json]`** runs the `manifest` case.
- **`run <module> [--fixture empty|<file>] [--params JSON] [--out DIR]`** runs the tool once and keeps the folder.
  It prints the protocol lines, the outcome, the insights (id, title, block types), notes and contract errors. It exits
  with the tool's code, or 124 when the tool was stopped.
- **`contract-test <module> [--json]`** runs the suite and exits 0 when it passes, 1 when not.

`validate` and `contract-test` exit 2 for a usage error, a missing file or an unreachable server.

Every run is `python -m dcs_tool_sdk <module>` in a new process, as the image's entrypoint starts it:

- in a folder laid out like the sandbox (`testing.Sandbox`);
- with stdin closed and stdout captured;
- killed at the manifest's timeout plus 5 s for the interpreter.

This finds what an in-process run cannot: a write to file descriptor 1 that bypasses the SDK's redirect, an import
that prints, a tool that ignores its deadline.

### 4. The fixture database is the developer's Postgres; no container runtime
A tool that reads views gets a scratch database (`dcs_tool_sdk.fixture_db`) on a server the developer names: `--pg`
or `DCS_TOOL_PG`, a DSN whose user may create databases and roles. In that database:

- the schema `engine_api_v1` holds one table per view, filled with `COPY`;
- a fresh login (`<db>_run`, two connections, as in ADR-0087) may use that schema and select from its tables, and
  nothing else.

The run gets the login's DSN in `DCS_DB_DSN`, as in the sandbox. The database and the login are dropped afterwards,
whatever happened. No message repeats a DSN.

A tool that reads no views gets no database, as in the sandbox (ADR-0088), and needs no server.

The CLI does not start Postgres itself: driving Docker would put a container runtime in the SDK, which D12 keeps out.
One `docker run` line in the CLI's help does it.

### 5. `tenant_a`: Northwind Fitness through the pipeline (P3-T3b2)
§7.8 asks for a fixture tenant "from the Messy Data Corpus". `tenant_a` is the corpus's company A, a gym chain with
three branches in Bengaluru. An integration test, `tests/tool_fixtures/test_tenant_a.py`, builds it from the
pipeline's own parts and compares the result with the shipped file:

1. Each of the company's files is parsed to Bronze as the parse worker writes it (the corpus harness).
2. Each table with a CBM entity gets the version P2-T16's acceptance gives it (ADR-0081): the mapping step's (a
   template, else the rules and the recorded model run), else the scripted review in `review.json`. All 24 load;
   none waits. The acceptance test now exposes these versions (`Outcome.docs`) and the Bronze of one company
   (`bronze_of`), so both tests read the same versions.
3. Each file is a source of its own, with a committed batch, in a tenant database made by sign-up. The transform
   loader loads every version with fixed tenant keys, as the transform worker does.
4. `drp.build` writes the DRP, and every `engine_api_v1` view is read back in the order of its columns.

Nothing in it depends on the clock or the run:

- core IDs are over the fixture tenant's ID (`t_fixture000`), not the database's;
- the keys are fixed, so pseudonyms and keyed IDs are too;
- every batch was extracted at the DRP's time (2026-01-01), so each freshness is 0;
- no view has a column that changes with the clock.

`DCS_UPDATE_GOLDEN=1` rewrites the file. It must be rebuilt after a change to the CBM, the corpus, the mapping step or
the loader, and the diff says what the change did to what tools see. The test needs Postgres and the embedding
model, so it is an integration test: CI's integration job and `make test-integration` run it; the unit runs skip it.

What it holds: 11 views with rows (695 bookings, 171 people, 161 memberships, 60 payments over 12 months, 40 leads
with their campaigns and ads, 31 parties, 12 employees, 81 messages), and a DRP whose finance domain is ready. The
views carry what `engine_api_v1` carries, so no names, e-mail addresses or phone numbers: employees' personal fields
are pseudonyms (ADR-0069). It also keeps what the pipeline does before entity resolution (Phase 7): each check-in
row's branch is a location of its own, so there are 540 locations with three names. A fixture shows tools the data
they will get, not the data we would like.

`dcs_contracts.contract_test.FIXTURES` is now `empty` then `tenant_a`, so every tool runs on both. The reference
tools that need data (`ref.customer_count`, `ref.revenue_by_month`) succeed on `tenant_a`; `ref.top_products` still
needs order lines, which a gym does not have. `dumps` (the file form, a view or a row per line) moved into
`dcs_contracts.tool_fixture`, and each shipped file must be its own dump.

## Consequences
- The engine team runs `dcs-tool contract-test` with what the registry runs, and sees the same report.
- Every reference tool passes: the ones without reads as unit tests, the ones that read views against a scratch
  Postgres (`engine/reference_tools/tests/test_contract.py`).
- A CBM change that alters a view fails `tests/tool_fixtures` until the fixtures are rebuilt (`DCS_UPDATE_GOLDEN=1`;
  `tenant_a` is rebuilt by its own integration test, which also fails after a change to the mapping step or the
  loader).
- The fixtures ride in `dcs_contracts`, so every tool image carries them (`empty` is 35 KB, `tenant_a` 377 KB).
- The suite is the same everywhere, but the runs differ. The CLI runs the developer's code in their Python; the
  registry runs the image in the sandbox, so only it checks the image's own dependencies and limits.

## Alternatives considered
- **The suite in the SDK.** The tool runner may not import the SDK (import-linter), and P3-T2b judges in the runner.
  Rejected.
- **Running the handler in-process (`execute`).** This is faster, but it cannot stop a handler at its timeout and it
  misses writes that bypass the redirect. Kept for the SDK's own unit tests (`Sandbox.run`).
- **Counting every failure on a fixture as a broken contract.** That would fail `ref.fail` and `ref.slow`, which the
  exit criteria require to pass, and it would test answers rather than the interface. A tool's answers are the engine
  team's own tests.
- **The CLI starting a Postgres container.** That puts a container runtime in the SDK (D12). Rejected; a DSN is
  enough.
- **Fixtures as SQL dumps.** These are harder to check before loading, and any SQL could be in them. Rejected for a
  JSON contract with allowlisted types.
