# ADR-0127: Webhook ingress
- Status: Accepted (P4-T6c). Builds on ADR-0116 (`webhooks` in Connector Spec v1), ADR-0117 (the extract),
  ADR-0118 (the secrets write path), ADR-0125 (`ScheduledSyncWorkflow`) and ADR-0126 (checkpoints). Narrows plan D7
  (§8 below)
- Date: 2026-12-20
- Spec references: §5.4 (connectors, webhooks), §14 (untrusted input); Phase 4 plan D7 and P4-T6c

## Context
A connector's spec may say that its vendor sends webhooks (`webhooks`: the streams they bring records of and the
`signature`: scheme, header, encoding and whose secret signs, `source` or `app`). A scheduled sync reads what changed
every hour by default; a webhook says it within seconds. Plan D7 asks for a public route that refuses unknown hooks,
caps size and rate, keeps the body where unverified bytes never reach locked landing, and a workflow that verifies
each event and turns the verified ones into a micro-batch of the same streams.

Two facts shape the design. Only the acquire worker may hold a source's secrets (ADR-0118), so control-api, which
takes the request, cannot check a signature. And a webhook is the vendor's word about a moment: delivered late,
retried for a day, or replayed by anyone who saw it, it may be older than what DCS last read.

## Decision

### 1. The route
`POST /v1/hooks/{connector}/{org_id}/{source_id}` on control-api, public (`hooks.py`, `routers/hooks.py`). The
organisation is in the path so the route reads that organisation's rows in its own scope (`org_tx`), never the
platform's. In order:

1. **The hook exists**: an active organisation's API source of that connector, whose newest connector version takes
   webhooks, holding a webhook secret. Every other case is the same 404 (the body differs only in `instance`).
2. **Signed**: the spec's signature header is present (401); its value is not checked here.
3. **Within limits**: `wheels.webhooks_per_minute` per source in a fixed minute window in Redis (429,
   `Retry-After: 60`; Redis away, the limit is not kept and a warning is logged), and `wheels.webhook_max_kib` per
   body (413, from `Content-Length` before a byte is read, else while reading).
4. **Kept**: the body's bytes, the signature header and the content type as an inbox document (§2). 503 when the
   store fails, so the vendor sends it again.
5. **Signalled**: `WebhookWorkflow` with the object's key (signal-with-start; 503 when Temporal is away). 202, empty.

A source that exists but takes nothing now (paused, waiting for a sign-in, in error) is answered 202 and nothing is
kept: a vendor switches off a hook that keeps failing (Razorpay after a day), and the source's schedule reads what
the hooks said once it runs again. Nothing logs a body, a header or a value.

`webhook_base_url` (deployment-owned, https in staging and prod) starts each source's URL; the API shows it on the
source (`ApiSourceOut.webhook`: the URL and when the secret was made) once DCS holds a secret.

### 2. The inbox
An inbox document (`dcs_contracts.workflows.inbox_document`, version 1: the body base64, the kept headers, when it
arrived) is written to the platform bucket's staging prefix, `staging/hooks/<tenant>/<source>/<sha256 of the
body>.json`, tagged `dcs-transient=inbox`, without Object Lock. Staging is where every unaccepted byte already waits
(tusd, e-mail-in, SFTP); the tenant's zones hold only what DCS accepted and are under the tenant's key. The same body
twice is one object, so a vendor's retry is one event. The acquire worker reads a key only under the source's own
prefix and reads only documents it can parse (`read_inbox_document` refuses anything else).

### 3. `WebhookWorkflow`
One per source (`wf:webhook:<tenant>:<source>`, queue `control`), signalled with each kept key. It gathers keys for
`wheels.webhook_batch_seconds` (default 30), then runs the same `ScheduledSyncWorkflow` a schedule runs (ADR-0125),
with trigger `webhook` and the keys as its `inbox`, under the source's one sync ID. The outcome decides each key:

- `synced`: dropped.
- `partial` or `failed`: kept for the next round, up to three tries, then dropped (the schedule reads the records).
- `sync_running`: kept, and the workflow waits again, each wait twice the last, up to 15 minutes.
- any other refusal (paused meanwhile, no credential): dropped at once.

Dropping is the acquire worker's `acquire.drop_inbox`, which deletes every version of the source's own keys and
refuses any other. The workflow continues as new after 100 rounds and ends when nothing waits.

### 4. Verifying, in the extract
`SyncSourceInput.inbox` makes the extract (ADR-0117) a webhook batch. It opens the source's `webhook_secret`
credential instead of its sign-in, asks the vendor nothing (no check, no cursor), and reads each key:

- not under the source's prefix: the activity is refused;
- gone (dropped by an earlier round): counted `missing`;
- not an inbox document: `unreadable`;
- a signature that does not match (`dcs_connector_sdk.webhooks.verify`, constant time): `forged`;
- not an event the connector reads (`webhook_records` or `webhook_time` raise): `unreadable`;
- otherwise an event, with its records of the chosen streams that `webhooks.streams` names.

Counts go in the extract's result and the run's stats (`webhooks`); a batch with any left out logs the counts, never
the bytes. Each verified event lands as one landing page of every stream it fills, its records that page's rows
(`sync.read_events`), and the Bronze writer is the one a sync uses, so a stream's mapping carries (ADR-0120). A
webhook page's row locator `$[n]` counts the stream's records within the event, not a JSON path into it. The manifest
says `incremental`, and nothing moves a cursor.

### 5. Order and replays
A connector with webhooks gives each event's time as the vendor signed it (`webhook_time`; Razorpay's `created_at`);
an event without one is `unreadable`. The extract orders the batch's events by it (the keys arrive in no meaningful order), so a record's
newest copy is its last row (the loader keeps the last). The batch's `extracted_at` (and the window's end) is its oldest event's time,
never later than the run's start. The loader already refuses to overwrite a fact a newer batch wrote (ADR-0058), so
a late, retried or replayed event can never put back an older state; at worst a fresh change in the same batch waits
for the next scheduled sync, which reads it from its cursor. Scheduled syncs stay the source of truth; webhooks only
make the data fresher sooner.

### 6. The secret
`POST /v1/sources/{id}/webhook-secret` (`sources:write`) makes a new random secret (`secrets.token_urlsafe(32)`),
seals it to the acquire worker's transit key and stores it as the `webhook_secret` credential through the same
`StoreCredentialWorkflow` (ADR-0118), audited as `source.credential_stored` with that kind. The answer (URL, secret,
header) is the only time the secret is shown; a new one replaces the old at once. 409 `no-webhooks` when the
connector takes none, 409 `no-webhook-secret` when its secret is the app's. Control migration 0022 lets
`dcs_control_acquire` read and write that kind. S-08's Schedule tab shows the URL, makes or replaces the secret (it
asks first), and shows a new one once, in memory only.

### 7. Settings
Panel (Wheels): `webhook_max_kib` (1024; 16–10240), `webhooks_per_minute` (600; 10–60000),
`webhook_batch_seconds` (30; 5–600). Deployment: `webhook_base_url`.

### 8. What D7 asked that waits
- **The app's secret** (`signature.secret: app`, as HubSpot signs with its app's client secret): the contract says
  it, the API refuses it (409), and no shipped connector uses it. It comes with the first connector that does.
- **A vendor's handshake GET**: no shipped connector's vendor sends one.
- **Queue**: D7 put the workflow on `acquire`; it runs on `control` because it starts `ScheduledSyncWorkflow`, the
  control worker's, so a webhook and a schedule follow the same rules under one sync ID.

## Consequences
- The infrastructure owes a staging lifecycle rule that expires objects tagged `dcs-transient=inbox` after a day
  (anything never dropped: a 503 after the write, a workflow that failed), and the acquire worker's role read and
  delete on `staging/hooks/*`. Dev has no lifecycle rules (as ADR-0031 notes).
- A webhook batch is a sync run with trigger `webhook` (`sync_run`'s check already allows it, migration 0019), in
  S-09's history as "Webhook".
- Every connector with webhooks implements `webhook_records` and `webhook_time`, and keeps its events in a fixture
  (`webhooks/events.json`, synthetic until recorded) its tests read.
- A forged hook costs a stored object, a signal and a read, bounded by the rate limit; the 404s give nothing away.
