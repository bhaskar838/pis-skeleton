# ADR-0039: Sources and runs: overview, run detail, pause and retry
- Status: Accepted (P1-T12b2); §4 extended by ADR-0040 (`PARSER_DISABLED` is retryable)
- Date: 2026-12-06
- Spec references: §5.11 (freshness SLO shown in S-01), §5.12 (the Floor 1 output contract), §9.2 S-01, S-08, S-09,
  §11 `source` and `sync_run`; ADR-0014 (browser uploads), ADR-0017 (the manifest), ADR-0036 (e-mail-in),
  ADR-0037 (SFTP drop), ADR-0038 (no files without an accepted DPA)

## Context
Phase 1 has three ways for files to arrive (browser upload, e-mail-in, SFTP drop) and one pipeline behind them. Each
received file is a `sync_run` of its source, with the pipeline's counts and verdicts in `sync_run.stats`. Until now
the only view was the upload centre (S-05), a list of files. The owner of a business could not see where data comes
from, whether a source is healthy, what happened to a particular file step by step, or do anything about a file that
failed because of a problem on our side, except send it again.

## Decision
### 1. S-01, S-08 and S-09 read the runs
`GET /v1/sources` returns each source (not deleted) with numbers taken from its runs: files received, runs, rows (the
sum of `stats.parse.rows` of succeeded runs), problems (failed or quarantined runs of the last 7 days), the newest
successful run and the latest run. `GET /v1/sources/{id}/runs` pages the runs newest first; `GET .../runs/{run_id}`
returns what each step found: size and SHA-256, the scan verdict and engine (and the malware name when one was
found), the sniffed format and flags, the parser and its counts, an archive's counts, and the registry batch.
Storage keys (the landing and manifest objects) are not returned. Everything needs `sources:read` (owner, admin,
data manager), changes need `sources:write`.

S-08 has the tabs a file source can fill: Overview, Tables (data-api `GET /v1/datasets?source_id=`), Sync history and
Settings. Schedule and Schema & drift arrive with the channels and phases that have them (P4, P7). S-09 shows the steps
as a timeline built from the counts, the tables of the run (`?batch_id=`) and why it stopped, in the reason texts the
upload centre already uses. The upload centre links each finished file to its run.

File sources have no schedule, so no freshness target either: S-01 shows "When files arrive". The freshness SLO and
its notification come with scheduled sources (P4).

### 2. Each run names its file
`upload.sync_run_id` points at a file's latest run only. Once a file runs again, its earlier runs would lose their
file. Control DB migration 0005 adds `sync_run.upload_id` (nullable, `ON DELETE SET NULL`), set by every channel when
it queues a run and backfilled from `upload.sync_run_id`. `ingest.finish` now also writes the stop reason into the
run's stats (`reason`), so a run keeps its own story after its file moves on.

### 3. Pause is one switch per source
`PATCH /v1/sources/{id}` renames (names stay unique per organisation, case-insensitive: 409 `source-name-taken`) and
pauses or resumes. A paused source takes no new files; files already received finish:
- browser uploads: `POST /v1/uploads` answers 409 `source-paused`;
- e-mail-in: the address's own switch in S-05 and the source's pause are the same switch (each sets the other), so
  messages are refused with `address-disabled` and bounced;
- SFTP: `open` answers `source-not-active` and the client sees "permission denied".

The audit records `source.updated` with `{renamed: true}` or `{status}`, never the names (a source may be named after a
customer). Deleting a source and its data is not offered: it belongs with data retention (OPEN_QUESTIONS Q7, G-05).

### 4. Retry runs the stored original again
`POST /v1/sources/{id}/runs/{run_id}/retry` starts a new run of the same file when all of these hold:
- the run failed or was quarantined for a reason a second attempt may not meet: `INTERNAL_ERROR` (the pipeline itself),
  `PARSE_FAILED` or `PARSE_TIMEOUT` (the sandbox stopping, often under load). Every other reason is a property of the
  file and would fail the same way;
- the file is stored in the landing zone (`landing_key` and `sha256` set): nothing is sent again, and the locked
  original is only read;
- it is the file's latest run, and the file has not been tried more than `wheels.max_run_retries` times (panel
  setting, default 3; after that DCS staff look at it);
- the source is active and the organisation has an accepted DPA (ADR-0038).

The new run has trigger `manual`, `retry_of` and `attempt` in its stats, and the workflow ID
`wf:ingest:<tenant>:<upload>.retry<n>`. The file goes back to `uploaded` and its error is cleared; the old run keeps its
reason. `ingest.land` already returns the stored object for a file that has one, so the run starts from the scan.
Each run is its own batch, so a retry never mixes with what an earlier run registered. Audited as
`file.retry_requested` with the old and new run IDs and the attempt.

## Consequences
- A run that failed after its batch was registered but before `ingest.finish` recorded success would register a
  second batch when retried. `finish` is a short database write retried by Temporal, so this needs `finish` to fail
  after all its retries; the batch's datasets would then appear twice and can be told apart by batch.
- Runs of a forced duplicate made before migration 0005 keep no file (the backfill can only follow
  `upload.sync_run_id`).

## Alternatives considered
- **Count from `upload` instead of `sync_run`:** a file is not a run once retries exist, and P4 runs have no file.
- **Retry any stopped run:** most reasons are the file's (corrupt, encrypted, unsupported); a retry would only fail
  again and use sandbox time.
- **Separate pause for the e-mail source and its address:** two switches for one thing, and a paused source whose
  address still accepted mail.
