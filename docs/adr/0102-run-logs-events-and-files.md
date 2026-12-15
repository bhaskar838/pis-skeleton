# ADR-0102: A run's log lines, live events and files
- Status: Accepted (P3-T7c1; §6 P3-T7c2). Builds on ADR-0083 (the Tool SDK's stdout lines), ADR-0086 (the sandbox and the
  launcher's events), ADR-0088 (`ToolRunWorkflow`), ADR-0089 (the `results` schema and its routes) and ADR-0094
  (the Engine bay's panel values)
- Date: 2026-12-15
- Spec references: §7.4 (the Engine Runtime Interface: progress and log lines on stdout, `/dcs/out/artifacts`),
  §7.6 (the runner), §10 (realtime events); Phase 3 plan P3-T7c

## Context
Until now the runner read a tool's stdout lines for progress only: it wrote `progress_pct` and `progress_msg` and
dropped log lines, and it measured the files a result declared under `/dcs/out/artifacts` without keeping them. T-05
polled the run every 3 s. P3-T7c asks for log lines an admin can read, progress pushed to the browser, files in the
object store, and a stub mount for a tool's model.

The stub mount was built with the sandbox (ADR-0086): each run gets an empty, read-only tmpfs at
`/dcs/models/<tool>/<version>`. Nothing is added for it here. The web side (T-05's live progress, log panel and
download links) is P3-T7c2 (§6).

## Decision

### 1. Log lines: in the tenant's `results` schema, per attempt, capped by the panel
Tenant migration 0015 (CBM 0.14) adds `results.tool_run_log (run_id, attempt, seq, level, msg, logged_at)`, keyed by
run, attempt and sequence, and `results.tool_run.logs_dropped`. The runner checks each line again with the contract's
`parse_line` (a level from the four, a message within 500 characters) and keeps the first `engine_bay.log_lines` of
an attempt (panel, default 500, 0 to 5000); the rest are counted in `logs_dropped`. Lines are written in batches at
most every 2 s, as progress is, and once more when the attempt ends however it ends. A new attempt starts with its
own lines and a count of 0; earlier attempts' lines stay.

A message is stored as the tool wrote it, except for what Postgres text cannot hold: NUL and a surrogate a JSON
string carries alone become U+FFFD. Without that a tool could fail its own attempt's bookkeeping with one line. The
same applies to the progress message.

A tool's log lines are its own words about its run. They never enter the platform's logs, which keep reason codes
and types only (ADR-0083), and they are shown as text.

### 2. Who reads them
`GET /v1/results/runs/{id}/logs` (data-api) returns the latest attempt's lines and its `dropped` count to
`tools:manage` (owners and admins). Analysts and viewers see the run, its result and its reason code, not its log.

### 3. Live events: IDs and states only
The runner publishes `tool_run.updated` on the organisation's channel (`t:<tenant>:events`, through Redis, which
`realtime-gw` already fans out to the org's sockets): `run_id`, `tool_id`, `status` and `progress_pct`, when the run
is recorded, when an attempt starts, with each progress write (at most every 2 s), when it ends and when it is
abandoned. An event never carries the tool's message, a log line or a figure: a browser that wants them reads the run
through data-api, under its role. A publish that fails is logged and the run goes on.

### 4. Files: the tenant's `exports` zone, best effort
When a result is kept and declares artifacts, the runner puts each declared file, the first of each name in the
output tar, at `tenants/<tenant>/exports/tool-runs/<run>/<file>` in the platform bucket, with its content type by
kind (`parquet`, `csv`, `json`, `model_card`) and the tenant and run as object metadata, encrypted with the tenant's
KMS key where the bucket uses SSE-KMS. The object key goes on its `results.artifact` row. `exports` has no Object
Lock: a run's files may be deleted by a later retention policy (P4 decides it). A file that cannot be stored keeps
its row (bytes, hash) without a key and the run keeps its result: the figures are in the result, the file is a copy.
The failure is logged by type.

The runner's S3 client is made on first use, so a worker without a store's credentials still starts and runs tools
that keep no files.

### 5. Downloads through data-api
`GET /v1/results/runs/{id}/artifacts/{key}` streams a stored file to `insights:read`, in 64 KiB chunks, as
`application/octet-stream` with an attachment disposition, `nosniff` and `Cache-Control: private, no-store`. It
serves an object only when the row's key is the one the runner writes for this tenant, run and file, so a row
pointing elsewhere is a 404. A store error is logged by type and answered 404. The listing says which files can be
downloaded (`downloadable`). Data-api reads with the client and bucket it reads Bronze with; it still writes nothing.

### 6. T-05 (P3-T7c2)
- **Live**: while a run is not over, T-05 subscribes to the organisation's events and reads the page again on its own
  run's `tool_run.updated`, and once when the subscription starts (an event published before then never reaches the
  tab). It polls every 3 s only while there is no subscription: not yet, lost (`useLiveEvents` now says so through
  `onDown`), or no realtime URL. The event's fields are never shown; the page shows what data-api returns.
- **Log**: people who manage tools see the latest attempt's lines under the run, each with its time (UTC) and level,
  the message as text, and how many more lines were not kept.
- **Downloads**: a stored file links to the app's route `/api/tool-runs/<run>/files/<key>`, which checks the IDs,
  refuses a request another site started (`Sec-Fetch-Site: cross-site`), asks data-api with the session's token and
  streams the body through unread, always as an `application/octet-stream` attachment, `nosniff`, never cached. The
  token never reaches the browser's scripts. A file without a key has no link, and the page says it could not be
  kept.

## Consequences
- Admins can see why a run failed in the tool's own words, and the platform's logs stay free of them.
- T-05 can follow a run without polling (P3-T7c2), and an event leaks nothing a person of the org could not read.
- Every stored file costs storage until a retention policy removes it; the line cap and the 2 s batches bound what a
  chatty tool costs the tenant DB.
- The tool runner now needs the object store's settings (compose passes them) and Redis.

## Alternatives considered
- **Logs in the platform's log pipeline**: a tool's words would mix with the platform's, which keep no free text
  (ADR-0083), and tenants could not read their own.
- **Log lines and messages in the events**: every socket of the org, a viewer's too, would receive them; an event
  says something changed, and the reader asks under its role.
- **Presigned URLs for downloads**: a link that works for anyone holding it, for its lifetime, and a bucket the
  browser must reach; data-api checks the role on every download instead.
- **Fail the run when a file cannot be stored**: the result's figures are already kept, and a retry would run the
  tool again for a copy.
