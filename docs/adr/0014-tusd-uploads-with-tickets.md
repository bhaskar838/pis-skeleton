# ADR-0014: Browser uploads go through tusd, gated by single-use tickets and keyed hooks
- Status: Accepted
- Date: 2026-12-03
- Spec references: §5.1 (file channels), §8.2 (tenant isolation), §8.5 (audit), P1-T1b; ADR-0011 (panel settings)

## Context
Customers upload files up to tens of gigabytes from the browser, over connections that drop. The upload must
resume, must land in our object store without passing through the API processes, and must never let one tenant
write into another tenant's space or overwrite an object it does not own. The ingest workflow (P1-T1c onwards)
needs a trustworthy record of who sent which file, how big it was, and where its bytes are.

## Decision
1. **tusd v2** (the reference server of the open tus resumable-upload protocol) runs as a sidecar. It writes to
   `<bucket>/staging/<tus id>` with S3 multipart uploads. Downloads and concatenation are disabled; the maximum size
   is the hard ceiling (100 GiB), the per-file limit is enforced through the ticket.
2. **Single-use upload tickets.** `POST /v1/uploads` (permission `sources:write`, org must be `active`) checks the
   panel limits `wheels.max_upload_mb`, `wheels.max_concurrent_uploads` and `wheels.upload_ticket_minutes`, creates
   an `upload` row in state `ticketed` and returns a 256-bit ticket. Only its SHA-256 is stored. The browser passes
   the ticket as tus metadata. Without an explicit source the file goes to the org's default "File uploads" source,
   created on first use.
3. **Hooks decide.** tusd calls control-api for three events, run as a system component in platform scope:
   - `pre-create` (blocking): the ticket must exist, be unused and unexpired, its org active, and the declared size
     must equal the ticket's. Deferred-length and concatenated uploads are refused. The hook **assigns the tus upload
     ID** (`<upload id>-<144 random bits>`), so the object key is ours and cannot be chosen or guessed by a client,
     and **replaces the metadata**, so the ticket is not stored next to the file. Refusals carry a problem+json body.
   - `post-finish`: size, offset, bucket and key must match what we expect; then the upload becomes `uploaded`, a
     `sync_run` is queued and `IngestFileWorkflow` starts on the `ingest` task queue with workflow ID
     `wf:ingest:<tenant>:<upload id>`. The hook is idempotent (tusd and our hook script retry): a repeat re-starts
     the same workflow ID, which Temporal treats as a no-op.
   - `post-terminate`: an unfinished upload becomes `cancelled`.
   The API never reads the bytes; the ingest workflow verifies the object (checksum, scan, copy to landing).
4. **The hook key travels in a header, never in a URL.** tusd's HTTP hooks cannot send a static header, and tusd
   prints its `-hooks-http` URL in its startup log (verified with v2.10.4), so a key in the URL would leak into
   logs. Instead tusd runs a **file hook** (`infra/tusd/hook.sh`, baked into `dcs-pis/tusd`) that forwards the hook
   request to `/internal/tus/hooks` with `X-DCS-Hook-Key: $DCS_TUS_HOOK_SECRET` (busybox `wget`, three quick
   retries). control-api compares the key in constant time before it parses the body; a wrong or missing key, or
   an empty secret (hooks switched off), answers 404.
5. **`/internal` is never public.** The route is hidden from OpenAPI, classified `internal` in the isolation suite
   (bearer tokens of any kind get 404 without the key), and the production ingress must not route `/internal/*`
   (P9 IaC). Only tusd reaches it, over the service network.
6. The upload server address (`tus_public_url`) and the hook secret are deployment-owned values, shown read-only
   in the panel (ADR-0011). The secret comes from the secrets manager in staging and production.

## Consequences
- Large, resumable uploads with no bytes through the API; tusd scales independently.
- Every received file has an audited trail: `source.created` (first time), `file.upload_started`, `file.received`
  or `file.rejected` / `file.upload_cancelled`. Audit details hold IDs and sizes, not file names.
- An upload that starts but never finishes stays `uploading`; it stops counting against the concurrency limit
  after `wheels.abandoned_upload_hours` (panel, default 24). The sweeper activity (`ingest.sweep_stale_uploads`, P1-T1c; scheduled from P1-T2a) expires such
  rows and unused tickets and deletes their staging objects and unfinished multipart uploads. After the copy to
  landing, every version of `staging/<id>` and `staging/<id>.info` is deleted.
- Landing copies stream once through the worker (S3 multipart, SHA-256 on the way). A file whose checksum the org
  already has is a duplicate under the panel policy `wheels.duplicate_upload_policy` (`skip` by default): the
  multipart upload is aborted before completion, so the immutable landing zone never holds a second copy, and the
  row points at the original. `POST /v1/uploads/{id}/reingest` lets the customer force one through, reusing the
  original's landing object.
- A hook that fails after its retries leaves the row in its previous state (`uploading`); the sweeper reconciles
  it against the staging object.
- tusd is pinned (`tusproject/tusd:v2.10.4`); upgrades must re-check the hook protocol and the startup log.

## Alternatives considered
- **Presigned S3 multipart URLs from the API.** No resume across browser sessions without our own protocol, and
  more client code. tus gives resume and a mature browser client (tus-js-client / Uppy).
- **Key in the hook URL** (`?key=`). Simple, but the key ends up in tusd's log and in proxy and trace URLs.
- **Network isolation only** (no key). One misrouted ingress rule would expose the hooks; the key keeps a second
  layer.
- **A header-injecting reverse proxy** in front of the hooks. Works, but adds a container per environment for
  what a 20-line script does.
