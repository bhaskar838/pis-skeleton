# ADR-0074: Pipeline routes: reading TPS versions, replaying and restoring
- Status: Accepted (P2-T13b2c). Builds on ADR-0068 (TPS versions, replay from Bronze and restore) and ADR-0071 (the
  Workbench's reads)
- Date: 2026-12-11
- Spec references: §6.6 (Tenant Pipeline Spec, replay and rollback), §10 (`/v1/tps`), §12 D-03 (version history
  with restore and replay); Phase 2 plan P2-T13b2c

## Context
ADR-0068 built TPS versions, `ReplayWorkflow` and restore, and left their routes to the Workbench: "This task adds
no route". The Workbench's version history (D-03) needs three things:
- the pipeline's versions;
- one version in full;
- a way to rebuild core, with the current pipeline or an older one.

A replay may take hours (its timeout is 12). The API cannot wait for it, as it waits for decisions, edits and dry
runs.

## Decision
### 1. Reads are data-api's
These routes need `pipeline:read` (owner, admin, data manager, analyst) and read `mapping.tps_version` as
`<tenant>_ro`. A TPS holds IDs, versions and hashes, never a value.
- **`GET /v1/tps`** lists the versions newest first, with a cursor. Each entry gives the hash, CBM version and
  reason, who made it, whether it is current, and how many datasets it holds.
- **`GET /v1/tps/{version}`** returns one version and its TPS document. The version must match tenant schema 0005's
  pattern, or the answer is 422.

### 2. A replay is started, not waited for
`POST /v1/tps/replay` (control-api) needs `pipeline:replay`: owner, admin and data manager. The body is
`{tps_version?, from_batch?}`, and any other key is refused.
- **Workflow.** It starts `ReplayWorkflow` on queue `transform` with the caller's org, tenant and `user:<id>` as
  the actor. Naming a version restores that version first (ADR-0068 §4); without one, the current version is used.
- **Answer.** 202 with the workflow's ID.
- **Workflow ID.** `replay:<tenant>:<random>`. A replay depends on the Bronze and specs present when it runs, so
  every request is its own replay. Two requests run one after the other under the replay lock; the second rebuilds
  the same rows.
- **Audit.** The request goes into the organisation's audit chain as `pipeline.replay_requested`, with the version
  (or `current`), the batch and the workflow ID. The tenant's own audit event, `core.replayed`, follows from the
  worker.
- **Version and batch not checked here.** control-api never opens a tenant database. The worker looks for them in
  the caller's tenant only, so another organisation's version or batch is "no TPS version" or "no such batch". The
  replay is then refused and writes nothing.

### 3. The person is told how it ended
- **Success.** The org's live channel already carries `core.replayed` (ADR-0068).
- **Refusal.** The transform worker now also sends `core.replay_refused`, with the version asked for and the reason,
  once the tenant's database is open. Reasons are spec paths, dataset IDs and rules, never a value.
- **What the Workbench does.** It waits for either event, then reads `GET /v1/tps` again.

## Consequences
- The Workbench's version history can show, restore and rebuild.
- A restore that is refused leaves the pipeline as it was: the restore and the loads are one transaction.
- control-api answers 202 for a version that may not exist. The Workbench sends only versions it listed, and an
  unknown one ends in `core.replay_refused`.

## Alternatives considered
- **Wait for the replay.** Rejected: hours are too long for an HTTP request.
- **A workflow ID per version and batch.** It would collapse double clicks, but `REJECT_DUPLICATE` would also refuse
  the same replay after new data arrived.
- **Check the version through a short workflow first.** Rejected: a second round trip only to answer 404 early. The
  replay checks it in its own transaction.
- **A separate restore route.** Rejected: a restore without a replay would make another version live while core
  still held the old rows. ADR-0068 ties them together for that reason.
