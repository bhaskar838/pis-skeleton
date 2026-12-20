# ADR-0068: Tenant Pipeline Spec versions, replay from Bronze and restore
- Status: Accepted (P2-T11). Builds on ADR-0044 (`mapping.tps_version`), ADR-0045 (deterministic core IDs) and
  ADR-0046 (the loader). Amended by ADR-0120: the TPS leaves carried versions out, and a restore moves them along
- Date: 2026-12-10
- Spec references: §6.5 (Tenant Pipeline Spec, replay), §17.8 (TPS skeleton); Phase 2 plan D10, P2-T11 and §4
  (determinism and replay tests); ADR-0063 (decisions), ADR-0065 (lookups pin their dataset)

## Context
SPEC §6.5 asks for a per-tenant document that says how the tenant's data is built: which mapping each dataset loads
with, and the CBM version. It has a semver and a content hash, and every change makes a new version.
`ReplayWorkflow(tps_version, from_batch)` rebuilds core from Bronze with a version, so a bad mapping can be rolled
back and recomputed. Plan §4 asks for two tests:
- **Determinism**: the same TPS version over the same Bronze gives byte-identical core rows.
- **Replay**: change a mapping, replay, and core is updated; then restore the old version.

Tenant schema 0005 already has `mapping.tps_version`: one immutable row per version, at most one current, never
deleted by the worker role. The loader stamps every core row with the current version (`NO_TPS`, "0.0.0", before
the first). Until now nothing wrote a version.

Three things already hold that a replay needs:
- Core IDs are UUIDs over the source record's identity (ADR-0045).
- A dimension's `valid_from` is its batch's `extracted_at`.
- A lookup names its dataset by ID (ADR-0065).

So loading the same Bronze again gives the same rows.

## Decision
### 1. TPS schema 1.0
`dcs_cbm.tps` holds the document as a Pydantic model. Plan D10 makes it internal, so its JSON Schema is pinned in
`dcs_cbm/generated/tps.v1.json` rather than in `/contracts`, and a test compares the two. The document has:
- `tps_schema` "1.0", `tps_version` (semver), `hash`, `cbm_version`;
- `sources`: each source with its streams;
- `datasets`: for each dataset with a live Mapping Spec version (`AUTO_ACCEPTED` or `ACCEPTED`), its batch, source,
  stream, target entity, spec ID, spec version and spec hash.

§17.8's schedules, entity resolution, data quality rules, graph and events come with the phases that build them.
Each brings a new TPS schema version, and the stored document names its own.

### 2. Two hashes
- **Spec hash**: the Mapping Spec document without `status`, `version`, `confidence` and `provenance`, as canonical
  JSON (sorted keys, no spaces). Those four change no row. A field's own confidence stays in, so a new proposal is a
  new spec.
- **Content hash**: the TPS schema, the CBM version and each dataset's spec hash, sorted by dataset. It names what a
  replay builds, whatever the version number. A copy of an older spec version has the older one's hash, so a
  restored TPS has the restored version's hash again.

### 3. A new version per change
`dcs_transform.tps.record` builds the live datasets. When they are not the current version's (another spec version,
a dataset more or less, another CBM version), it writes a new current version with its audit event
(`mapping.tps_recorded`, who and why). The number goes up:
- major when the CBM version changes;
- minor when a dataset is added or left out;
- patch otherwise. That includes a new spec version that computes the same thing: the version changes, the hash
  does not.

The first version is 1.0.0. A transaction lock keeps two writers from taking one number.

`record` runs in the transaction that makes a spec live, so the TPS never lags behind the specs:
- `mapping.decide_version`, when it auto-accepts;
- `mapping.record_decision`, when a person accepts. A person confirming an auto-accepted version changes no spec,
  so no new version is written.

A replay also records first, which catches specs written by anything else.

### 4. Restore writes forward
`tps.restore(version)` makes an older version's mappings live again:
- A dataset whose live version computes something else gets a new `ACCEPTED` version. It is a copy of the version
  the older TPS names: the same document and proposer, with `reviewed_by` set to whoever restores and the older
  version's dry run.
- The dataset's live version is superseded.
- A live dataset that the older TPS did not hold has its live version superseded.
- Then `record` runs. Its reason is "restored <version>", and `mapping.tps_restored` lists what changed.

Nothing is deleted or moved back. Spec and TPS versions are immutable, and the history reads in the order things
happened. The Mapping Spec contract has no "restored from" field, so the audit event and the TPS reason say it.

### 5. Replay: one activity, one transaction
`ReplayWorkflow` on queue `transform` runs one activity, `transform.replay`. The whole replay is one transaction of
the tenant DB, so core shows the build before or the build after, never half of one:
1. **Begin** (`dcs_transform.replay.begin`):
   - It takes the replay lock. Each load takes the same lock shared, so no load runs during a replay.
   - It settles the TPS. A version that was asked for is restored, which does nothing when the live mappings are
     already its own. Without one, the live mappings are recorded.
2. **Plan**: the TPS's datasets whose batch is committed and was extracted at or after `from_batch`'s batch (every
   batch without it). They are ordered by `extracted_at`, then batch ID, then dataset ID.
3. **Rewind**: delete every core row written by a batch from then on, and those batches' quarantine rows that no one
   has released. A dimension's version that such a row had closed becomes current again. Core is then what the
   earlier batches built.
4. **Load**: the planned datasets, in order, with the ordinary `prepare` and `load`, each a savepoint.
5. **Finish**: the audit event `core.replayed`, then `core.replayed` to the org's live channel.

If a dataset cannot load, the replay is refused and nothing is written. The activity heartbeats. A failed attempt
wrote nothing and starts again, and a retry after a commit finds nothing to restore and rebuilds the same rows. The
timeout is 12 hours.

Rows of a batch from then on whose dataset the TPS no longer holds are not written again. That is how a restore
removes a dataset's rows.

### 6. What determinism means here
The same TPS version over the same Bronze gives the same core rows, column for column, except `ingested_at`, which
records when a row was written. The integration tests hash every core table and check four cases:
- a replay gives what the loads gave;
- a second replay gives the same;
- a replay from an empty core gives the same;
- a replay from the later batch gives what the full replay gave, and leaves the earlier batch's rows untouched.

### 7. Who starts a replay
`ReplayInput` carries the org, the tenant, the actor (`user:<id>` or a process name, which the Mapping Spec's actor
rule must accept), an optional version and an optional batch. The Mapping Workbench's version history (P2-T13b)
will start it through control-api, as decisions run today (ADR-0063). This task adds no route.

## Consequences
- **A rejected mapping can be undone.** A person can restore any earlier pipeline and rebuild, and every step is
  audited.
- **Loads wait during a replay.** A replay holds one transaction over the whole core, so the tenant's other loads
  wait for it, and its time and WAL grow with the core. That suits Phase 2's tenants. A replay in chunks would need
  another way to keep core consistent for readers.
- **Facts and a partial replay.** A fact row has one version. A replay from a later batch deletes the fact rows that
  batch wrote. If the new mapping no longer produces one of them, it does not come back with the earlier batch's
  values. A replay from the first batch rebuilds everything.
- **A restore can leave out later datasets.** Restoring a version also restores its set of datasets, so a dataset
  that arrived later leaves the pipeline. Restoring a later version brings it back.
- **The major version climbs.** Each tenant migration that changes the CBM version makes the next recorded TPS a
  new major version.
- **Specs written elsewhere wait.** A spec made live outside the mapping worker gets its TPS version at the next
  record or replay, and loads until then stamp the version that was current. The Workbench (P2-T13b) will record in
  the transaction that changes the status.

## Alternatives considered
- **A content hash over spec IDs and versions.** Rejected: a restore could never show that it built the same
  pipeline again.
- **A new TPS version only when the hash changes.** Rejected: the current version would then name a superseded spec
  version.
- **One activity and one transaction per dataset, as loads run.** Rejected: readers would see a half-rebuilt core,
  and a failure part-way would leave two builds mixed.
- **Loading every dataset again without a rewind.** Rejected for two reasons. The loader leaves a newer current
  version alone, so an older batch's closed version would keep the old mapping. And a dataset that left the
  pipeline would keep its rows.
- **Restoring by making the older TPS row current again.** Rejected: the spec statuses would no longer match the
  current TPS, and the history would stop reading in order.
- **The TPS schema in `/contracts`.** Plan D10 keeps it internal: no other system reads it.
