# ADR-0117: The acquire worker, sync state and the egress guard
- Status: Accepted (P4-T4b). Builds on ADR-0016 (Object Lock), ADR-0017 (the Ingestion Manifest), ADR-0038 (consent),
  ADR-0116 (the Connector SDK). P4-T5a adds how a source's credential is stored (plan D4); P4-T5c the token
  lifecycle and `needs_reauth`; P4-T6b rate limits and resuming a sync mid-stream. Amended by ADR-0119 §4: tables
  are no longer numbered across the batch's streams; by ADR-0126 §4: a retried extract resumes from its checkpoints;
  by ADR-0127 §4-§5: an extract with an `inbox` reads verified webhooks instead of the vendor, as of its oldest event
- Date: 2026-12-19
- Spec references: §5.4 (connectors, incremental cursors), §5.5 ("only the acquire worker decrypts"), §5.12 (the
  registry commits every channel's batches), §8.8 (SSRF), §11.1 (`connector_version`); Phase 4 plan D2, D3

## Context
ADR-0116 gave connectors a way to read a vendor's API into landing pages and Bronze on local disk. Something has to
run them: open the source's credential, reach the vendor and nothing else, upload what was read under Object Lock,
have the batch registered, and remember where each stream stopped, without a cursor ever moving past records that
were not kept. The plan's D3 makes that a worker of its own, with its own login and no tenant database.

## Decision

### 1. One workflow per sync, one sync per source
`SyncSourceWorkflow` on queue `acquire`, ID `wf:sync:<tenant>:<source>` (`dcs_contracts.workflows.sync_workflow_id`):
Temporal refuses a second start while one runs, so a source syncs one run at a time. Its input holds IDs and the
streams to read again from their start date (`full_refresh`), nothing more. Four activities:

- `acquire.begin`: the run is this source's and still `queued` (or already this workflow's, on a retry); the source
  is an `api` source, `active`, of a connector this image ships. Otherwise the run ends: `cancelled` for a source
  paused or deleted since, `failed` with a reason code for the rest, or nothing at all when the run had ended before
  (`skipped`).
- `acquire.extract`: opens the credential, checks the source (`check`), reads each chosen stream from its cursor
  (`sync.read_source`), uploads the landing pages, Bronze parts and the batch's manifest. The connector's clock is
  the run's `started_at`, so every attempt reads up to the same moment, the manifest's `window.to`. It heartbeats
  the counts read so far; a cancelled activity stops at the next page.
- `registry.register_batch` on queue `registry` (the control worker), exactly as for a file: the batch is committed
  in the tenant database, or it is not.
- `acquire.commit`: only then, each stream's `state_after` from the **stored** manifest into `sync_state`.
- `acquire.finish`: the run's outcome, reason and counts; `last_sync_at` when records were synced.

Then, as for files, the batch is profiled and each dataset mapped; neither can fail a committed sync.

A stream that fails fails alone: its records are dropped, its cursor stays, the others land, and the run is
`partial`. The run is `failed` when the check fails (its reason: `unauthorized`, `forbidden`, `vendor_error` …) or
every stream fails. A stream with nothing new is `empty` and lands nothing; when no stream landed a record there is
no manifest and nothing to register. A refusal (`SyncRefused`: no credential, a stored setting a person has to
change) is never retried and ends the run as `REFUSED`; an activity that keeps failing ends it as `INTERNAL_ERROR`
and fails the workflow, so it shows in Temporal.

### 2. Sync state (`sync_state`, Control migration 0019)
One row per (source, stream): the SDK's `StreamState` as JSON (the cursor and the hashed keys of the records at it,
never a record's value), the connector version that wrote it, and the batch and run that read up to it. Cursors
move on only after the registry committed that batch, and only from the manifest stored under Object Lock: a sync
that dies before reads the same records again and never skips one, and no cursor passes through Temporal's
history. A state that cannot be read is logged and the stream is read from its start date.

### 3. Batches under Object Lock
A batch's ID is UUIDv5 of the run and the extract attempt. A retried attempt writes under a prefix of its own, so
its parts never mix with what a failed attempt left locked; those objects are named by no manifest and nothing reads
them. Keys follow the parse worker's layout: `landing/<source>/<stream>/batch=<batch>.jsonl.zst`,
`bronze/<source>/<dataset>/batch=<batch>/part-NNNNN.parquet`, `bronze/<source>/_manifests/batch=<batch>.json`.
Each object carries the tenant and batch IDs as metadata, SSE-KMS with the tenant's key where the deployment
encrypts, compliance-mode Object Lock (`wheels.raw_lock_days`) where it locks, and its SHA-256: an object already
stored with the same bytes is not written again. Tables are numbered across the batch's streams (`t001_orders`,
`t002_orders_lines`, `t003_customers`). The manifest names the consent in force when the run began.

### 4. The egress guard (`egress.py`)
A sync reaches only the hosts its connector names: `BASE_URL`, `HOSTS`, and the address settings its spec lists
under `hosts` (a host the owner types). Every connection is checked when it is made, not when the URL is read:
the guard resolves the name, refuses the host when **any** answer is not a public address (private, loopback,
link-local and the metadata address, shared and reserved ranges, multicast; IPv6 mapped, NAT64 and 6to4 judged by
the IPv4 they carry; Teredo refused), and connects to the address it checked, so a name cannot resolve differently
between the check and the connection. Redirects (at most five) are checked the same way, proxies are refused and
the environment's proxy settings ignored, and only `https` is allowed. A refusal is the SDK's `blocked_address`.
`acquire_private_hosts`, a deployment value for the vendor simulator, lets named hosts be private and plain http;
the settings refuse it in staging and production.

### 5. Its login and what it holds
`dcs_control_acquire` reads one organisation at a time (RLS): the API source's columns a sync needs, its runs, cursors
and consent, the tenant key, and only its sources' own credentials (`source_auth`, `oauth_token` with a source: a
restrictive policy for each command, so even platform scope sees no other kind). It writes runs' progress, cursors,
its sources' credentials (P4-T5a) and `connector_version`, and deletes nothing (`tests/isolation/test_acquire_role.py`).
It opens no tenant database and imports neither the tenant login code nor the registry nor the Model Gateway
(import-linter). Errors, logs, events and history carry IDs, stream names, counts and reason codes only.

### 6. Connectors it ships
Connectors are Python packages that name their class under the `dcs.connectors` entry points. At start the worker
loads them, checks each spec, and records each version in `connector_version` with the spec's SHA-256 and the
image digest; a version already released with another spec stops it (a changed spec is a new version). Like the tool
registry's tables, `connector_version` has forced RLS: every scope reads it, and only platform scope inserts, as the
worker does at start.

## Consequences
- A sync is replayable from what is stored: landing holds the pages as received, Bronze is rebuilt from them, and
  the cursor follows the committed batch.
- A worker killed mid-stream reads that stream again from its last committed cursor; the boundary keys and the
  registry's per-batch commit keep duplicates out. Checkpoints inside a stream are P4-T6b's.
- A source's sync waits for the one before it. Concurrent syncs per organisation are capped by P4-T6a's schedules.
- The guard costs a resolution per connection; it is the only way a host the owner typed is safe to reach.
