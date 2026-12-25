# ADR-0149: The connector contract suite and the nightly live job
- Status: Accepted (P4-T11). Builds on ADR-0116 (the Connector SDK), ADR-0126 (retries), ADR-0123 (token refresh),
  ADR-0147 (drives)
- Date: 2026-12-23
- Spec references: §14.2 (no live call in CI; a nightly live job), §14.4 (the connector contract suite); Phase 4 plan
  P4-T11, question 1

## Context
Each connector's tests covered its own vendor's quirks, but nothing held every connector to the same promises: a check
that fails cleanly, streams read to their end, retries on 429 and 5xx, a refused token read as such, a valid manifest.
The plan asks for a suite generated from `spec()` over all connectors, and a nightly job against the vendor accounts
that exist (none yet: every cassette is synthetic or recorded on the build server, P4-Q1).

## Decision

### 1. `dcs_connector_sdk.contract_test.run(cls, cfg, cassettes, now=...)`
The cases come from the connector's spec and its cassettes, never from the vendor:

| Case | Passes when |
|---|---|
| `spec` | the spec keeps to Connector Spec v1 and names the connector's streams (a failure stops the suite) |
| `check` | the check passes on `check.json`, and an account refusing every request (401) fails it with a `CheckReason`, never an exception |
| `discover` | the spec's streams, the same every time |
| `read` | each stream, from `<stream>.json` alone, reads to its last page (every interaction played), keeps records, each with its primary key, and no checkpoint moves the cursor back; any exception is a finding |
| `retry_429`, `retry_5xx` | the first request answered 429 (`Retry-After: 0`) or 503, the read is tried again and keeps the same records |
| `unauthorized` | a read the vendor refuses with 401 fails with `unauthorized`, which an OAuth source's sync turns into a refresh |
| `manifest` | the streams' Bronze (the acquire worker's writer) and a batch manifest of them keep to the Ingestion Manifest contract |
| `hostile_hosts`, `no_secret_logged`, `webhooks` | the security cases P4-T12 added (ADR-0150) |

A drive's read cases are each pick's `stat` and `download` from `files.json` (with the retry and 401 cases on `stat`);
it has no manifest of its own. Findings name a case, a stream and what broke, never a value. Each connector's tests
call `run` once with the config its cassettes were written for (`test_the_connector_keeps_the_contract_suite`), so a
connector added later keeps the contract by the same line; `tests/connector_contract` fails when a connector's tests
do not call it. The suite's own tests (`test_contract_test.py`) show every case failing on a connector made to fail it.

All 28 connectors (the phase's 25 and the three drives) keep it.

### 2. The nightly live job (`.github/workflows/connectors-live.yml`)
Once a night and by hand, a matrix over every connector runs `python -m dcs_connector_sdk.live <connector>` with the
repository secret `DCS_LIVE_<CONNECTOR>` (`{"auth_type", "settings", "credentials"}`): the check, then each default
stream's first page (a drive: each pick's version), printed as counts only, never a value or a credential; nothing is
kept. Without the secret a connector is skipped. `tests/connector_contract` keeps the matrix equal to the connectors.
An account the owner opens is turned on by adding its secret; its cassettes are then re-recorded (`cassette.Recorder`).

**Added in P5-T10:** the two warehouses, BigQuery and Snowflake, are databases with a vendor to call (ADR-0173), so they
are in the matrix too. Discovery, then two syncs of three tables at the most, those with a key and a cursor first: the
second sync asks what every later one asks. At most 500 rows a table and 1 GB scanned, since the account is billed for
both, and a table is told by its number, never its name. Every other database runs its real engine in its own tests.

## Consequences
* A connector's promises are checked alike; a vendor's quirk stays in its own tests.
* The live job costs nothing until an account exists; with one, it catches a vendor's change within a day.
* The suite reads synthetic cassettes: it proves the connector keeps the contract against the vendor's documented API,
  not that the documentation is right. Recordings and the live job close that gap per vendor (P4-Q1).
