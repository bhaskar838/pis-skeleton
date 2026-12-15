# ADR-0088: The tool runner: one run, its attempts, and what it keeps
- Status: Accepted (P3-T7b2a; §7, compose and the run end to end, P3-T7b2b). Amended by ADR-0094 (P3-T6b):
  `prepare` checks the entitlement, and the runner counts each exited attempt's sandbox seconds
- Date: 2026-12-12
- Spec references: §7.5, §7.6, §11.2; Phase 3 plan D4, D6, D9, P3-T7b2

## Context
The launcher (ADR-0086) runs one sandbox when it is given a `RunSpec`. Each run's own database login (ADR-0087) and
the `results` schema exist. Something has to put these together for one run of one tool version for one tenant:

1. find the version;
2. check the run against the manifest and the operator's limits;
3. give the run a login;
4. hand the launcher its spec;
5. follow the run;
6. read and check what the tool wrote;
7. keep the results;
8. take the login away again.

That something must not hold the container runtime (plan D4) or the cluster admin.

## Decision

### 1. A worker on queue `tools`
`services/tool_runner` is a Temporal worker on queue `tools` with three activities, `tools.prepare`,
`tools.attempt` and `tools.abandon`, and one workflow, `ToolRunWorkflow`. The names and the dataclasses it passes
(`ToolRunInput`, `PreparedRun`, `AttemptInput`, `ToolRunResult`) are in `dcs_contracts.workflows`, as for the other
workers. Whoever starts a run names the workflow after it, `wf:tool-run:<tenant>:<run ID>` (SPEC §12, ADR-0089). The
worker runs at most four attempts at once and sweeps expired run logins every five minutes.

It holds:

- its Control DB login, `dcs_control_tools` (Control migration 0014). It reads the tool registry, the org's
  country and business profile, panel values, and the org's tenant key and `tenant_db_role:rw` credential (a
  restrictive policy, as for the other workers). It writes nothing there;
- `dcs_engine_runs` (ADR-0087), to make and drop run logins;
- the launcher's Unix socket (`launcher_socket`).

It writes the run and its results in the tenant database as `<tenant>_rw`, through `TenantRw` after the
`TenantContext` check. Import-linter forbids it the launcher's code, Docker, the other workers, the Tool SDK and the
reference tools.

### 2. `tools.prepare`
`prepare` finds the version. Until P3-T2b publishes versions and P3-T6 checks entitlements, a version is runnable
when it is `imported` or `published`. A version that is missing or not runnable is refused (`ToolRunRefused`, not
retried) and leaves no row; the API checks first (P3-T8a).

It then checks two things:

- **the manifest's `compute` against the panel's caps.** The caps are Engine bay settings: CPU 2000 thousandths, memory
  4096 MiB, time 900 s, output 200 MiB, retries 2. A run that asks for more than a cap is refused
  (`compute_above_cap`), never given less: a tool short of what it asked for fails in ways nobody can read. Retries
  are capped instead: a run has one attempt plus the manifest's retries, at most the panel's.
- **the parameters against the manifest's `params_schema`** (JSON Schema 2020-12). A schema that is not one breaks
  every run.

It records the run in `results.tool_run`, once (a retried activity finds the row), with the tenant's latest DRP
snapshot. The row is `queued`, or `invalid_params` / `failed` with its reason code when the run cannot start.

### 3. `tools.attempt`
One attempt, under the run's ID:

1. If the row says this attempt already ended, it returns that and changes nothing (the activity was retried after
   its work was done). Otherwise the row becomes `running` with the attempt's number, and the caps are checked again:
   the panel may have lowered them since `prepare`.
2. The run's ToolRunRequest:
   - its locale from the org: the currency, time zone and fiscal year start of its business profile when they are
     well formed (else `XXX`, `UTC`, `01-01`), and the country's number format from the DSL's amount locales (else
     `en_US`);
   - its deadline: now, plus the manifest's timeout, plus five minutes to pull the image and make the sandbox.
3. A run login valid until the deadline plus two minutes, when the manifest reads any `engine_api_v1` view. A tool
   that reads none gets no login and no database.
4. The `RunSpec` to the launcher: the image by repository and digest, the limits, the request, the DRP snapshot, the
   login. Then its events, until `exit` or `error`. The tool's lines are not kept or logged here (P3-T7c streams
   them). A progress line is checked again against the contract and kept on the row, at most every two seconds.
5. After `exit`, `/dcs/out` as a tar, at most the output cap plus 1 MiB, spooled to a temporary file over 8 MiB.
   Only regular files count: `out/result.json` (at most 8 MiB) and flat files in `out/artifacts/`, which are hashed
   in chunks. The result must keep to the InsightResult contract, name this run and this tool, use only the
   manifest's outputs, and name only files the tool wrote.
6. Whatever happened, in this order: the sandbox removed, then the login dropped. No connection outlives the run.
7. The row ended in one transaction with the run's status. When the run kept its result, its insights, artifacts
   and action proposals are stored, each once per key. Proposals are stored, never executed (plan D9).

| What happened | Status, reason | Another attempt? |
|---|---|---|
| exit 0, a valid result | `succeeded` | no |
| exit 0, no result / a result that breaks the contract | `failed`, `no_result` / `invalid_result` | no |
| `/dcs/out` unreadable | `failed`, `output_unreadable` | no |
| exit 10 (`InsufficientData`) | `needs_data`, its result kept | no |
| exit 20 (parameters) | `invalid_params` | no |
| any other exit | `failed`, `tool_error` | yes |
| killed at its timeout / out of memory | `timed_out`, `timeout` / `failed`, `out_of_memory` | no |
| the launcher's `error` event / no final event | `failed`, `sandbox_error` / `sandbox_lost` | yes |
| the launcher refused the spec (422) | `failed`, `sandbox_refused` | no |

The launcher busy (409: the run's earlier sandbox is still there, so it is removed first; 429: no room), out of reach
or failing, and the tenant database out of reach, are errors. Temporal retries the activity, up to six times, and
these tries do not count as attempts. The launcher frees a run ID when its sandbox is removed, so every attempt and
every try uses the same run ID. The activity heartbeats every ten seconds: if its worker dies, the next try finds the
attempt ended or starts it again.

### 4. The workflow and `tools.abandon`
`ToolRunWorkflow` prepares the run, then gives it up to its number of attempts. Another attempt follows only a
retryable ending, after 30 s times the attempt's number. Each attempt may take the manifest's timeout plus ten
minutes. When an attempt's activity fails for good (every try failed, or a refusal), `tools.abandon` records the run
as `failed`, `sandbox_unavailable`, retried until the tenant database answers, so no row stays `running`.

### 5. Logs
The runner logs IDs, the tool and version, the status and the reason code. It never logs the tool's words, parameters,
results or passwords, and it logs failures by type. The launcher's 422 problems are the contract's `path: rule`
strings, without values. A run's `stderr_tail` (ADR-0086) is the tool's own output and stays untrusted: the runner
keeps it nowhere.

### 6. Tests
- **Unit:** the plan (caps, limits, locale, outcomes), reading `/dcs/out` (links, sizes, paths), the launcher client
  over a mock transport, and the worker's wiring and sweep.
- **Integration, real Control and tenant DBs with a fake launcher:**
  - a run reads `engine_api_v1` with its own login while it runs, and the login is gone before and after;
  - the run's request is valid and its results are stored;
  - a tool that reads nothing gets no login, and the latest DRP;
  - every ending in the table above, and a retry of an ended attempt that changes nothing;
  - refusals, the caps lowered after `prepare`, a busy launcher, and abandon.
- **Isolation suite:** `dcs_control_tools` reads one org at a time, `rw` credentials only, and writes nothing
  (`tests/isolation/test_tools_role.py`).
- **Integration, the workflow on Temporal's time-skipping server with stub activities:** which attempts follow
  which, what Temporal retries, and when the run is abandoned.

### 7. In compose, and a run end to end (P3-T7b2b)
Compose's `tool-runner` runs `python -m tool_runner.worker` from the Python image as its user `dcs`, with group 10001
added: the launcher's socket directory is `root:10001`, mode 0750, so the runner reaches the socket and no other
service does. It mounts the key volume and the launcher's socket volume, and it has neither the Docker socket nor a
port. It starts after the Control DB migrations, Temporal and a healthy launcher. The launcher's allowlist names
`postgres` on `dcs-pis_default`, which is what the runner puts in each spec (`DCS_TENANT_DB_HOST`).

`test_runs_docker.py` runs tools end to end wherever there is a Docker daemon (the build server, CI):

1. `scripts/push_tools.sh` (`make tools`) builds the reference tools and pushes them to a real registry;
2. control-api's registry route imports them by digest;
3. the runner's activities run them through the real launcher against a real tenant database, which the run's
   sidecar reaches by name on a network of its own;
4. `ref.revenue_by_month` reads the invoices seeded in the tenant's core through the run's own login and stores its
   total; on a tenant without data it ends `needs_data`; `ref.echo` runs without a database;
5. after each run, no container, network, volume or login is left.

Its first run found that a real tool could not write its result: Docker copies an image's directory (its files,
owner and mode) into an empty named volume mounted over it, and the tool base image's `/dcs/out` is
root-owned. The launcher now mounts every volume with `NoCopy` (ADR-0086, amended), so nothing of the image
reaches the run's volumes; the hostile-tool test's image now carries a root-owned `/dcs/out` with a planted
file and checks the tool sees neither. `seed_core` writes facts as the loader does (one row, no SCD columns).

## Alternatives considered
- **Give a run that asks for too much what the cap allows.** It would run short of what it was built for and fail in
  ways nobody can read. Refusing it says what is wrong and who can change it.
- **One activity for the whole run, retried by Temporal.** A retry after a tool's own failure would be invisible to
  the row and to the tool's retry count. Attempts belong to the run; tries belong to the plumbing.
- **The launcher keeps the results.** It would need the tenant's credentials, and it must not hold anything but the
  container runtime (plan D4).

## Consequences
- A run login reads every `engine_api_v1` view, not only the manifest's `reads` (P3-Q6).
- The server's and every dev `.env` need `DCS_ENGINE_RUNS_PASSWORD` and `DCS_CONTROL_TOOLS_PASSWORD` (`make env`).
- Until P3-T7c, a run's progress is on its row, its tool's log lines are dropped, and its artifacts are hashed but
  not stored.
