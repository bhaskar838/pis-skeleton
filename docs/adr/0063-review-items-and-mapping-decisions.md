# ADR-0063: Review items for mappings, and where people read and decide them
- Status: Accepted for P2-T8a (review items and the data-api routes that read them). §4, the decisions and Mapping
  Memory, is the design P2-T8b and P2-T8c build; they amend this ADR if it changes
- Date: 2026-12-09
- Spec references: §2 P7 (human in the loop by confidence), §6.4 step 5 (decide: else the review queue) and step 7
  (Mapping Memory), §9 D-03 and D-04; Phase 2 plan D8, P2-T8; ADR-0050 (the mapping workflow), ADR-0062 (drafts
  wait for their dry run)

## Context
Since ADR-0062 every new Mapping Spec version is stored as a draft. A draft becomes `AUTO_ACCEPTED` only when the
mapping found it auto-acceptable and its dry run passed. Every other draft waits for a person, but nothing told
anyone: the version sat in `mapping.mapping_spec` with its reasons spread over its `auto_acceptable`, its
`dry_run` and the workflow's result. A dataset nothing could be proposed for left no row at all.

The tenant DB has had a place for this since Phase 1: `raw_registry.review_item` (tenant migration 0002). It holds
an ID, a dataset or batch, a kind, a status (`open`, `resolved`, `dismissed`), a JSON payload, and who resolved it
and when. D-04, the review queue, lists these items. D-03, the Mapping Workbench, decides mapping versions.

## Decision
### 1. The mapping worker opens review items
- **`mapping_spec`**, about one version. `mapping.decide_version` opens it in the same transaction as the decision,
  for every draft that stays a draft. The payload holds:
  - the version (`spec_id`, `version`), its `target_entity` and its `confidence`;
  - `reasons`, most decisive first:
    - `not_auto_acceptable`: below τ_auto, auto-acceptance off, or the LLM budget spent (ADR-0056);
    - `dry_run_failed`: an assertion failed, or the dry run was refused;
    - `dry_run_missing`: the dry run did not finish;
    - `live_version`: another version of the dataset is live;
  - `failed_checks`: the names of the dry run's failed assertions.
- **`dataset_unmapped`**, about a dataset nothing could be proposed for. `mapping.map_dataset` opens it with the
  mapping's notes as `reasons`.
- **Workflow change.** The workflow now decides a version even when its dry run could not run, so its item opens
  too. Runs started before this change keep their old path (`workflow.patched("decide-after-failed-dry-run")`).
- **IDs.** An item's ID is a UUIDv5 over its kind and subject (the version, or the dataset), under a fixed
  namespace. A retried activity, or a dataset mapped again, finds the open item and opens no second one
  (`ON CONFLICT (id) DO NOTHING`). Opening an item writes `review.opened` to the tenant's audit log and to the
  organisation's live channel.
- **Auto-acceptance.** Accepting a version without a person resolves its open item, if it has one. This only
  happens when a decision is retried after the dry run finally ran.
- **No values.** The payload names versions, entities, reasons and checks, never a cell value. The dry run's full
  summary stays with the version (ADR-0062), and the Workbench reads it there.

### 2. data-api reads them
- `GET /v1/reviews` lists the active organisation's items, newest first, with a cursor. It filters by `status`
  (default `open`), `kind` and `dataset_id`, and shows the dataset's name.
- `GET /v1/reviews/{review_id}` returns one item.
- Both need `studio:read` and read the tenant DB as `<tenant>_ro`, like every data-api route. An item ID from
  another organisation is not found. The isolation suite attacks both routes with tenant B's item.

### 3. Kinds later phases add
Drift, data quality and entity resolution will open items of their own kinds in the same table, with the same
rules: a deterministic ID per subject, and a payload without values. D-04 lists every kind; each kind's page
decides it.

### 4. Decisions and Mapping Memory (P2-T8b, P2-T8c: the design they build)
- **Where a person decides.** data-api stays read-only (`<tenant>_ro`, no Temporal client). A decision goes
  through control-api: `POST /v1/mappings/{spec_id}/decision` with `accept` or `reject` (`mapping:approve`). It
  runs a short `MappingDecisionWorkflow` on queue `mapping` and waits for its answer. A version that is not in the
  organisation's tenant DB is not found (404), and one that is no longer a draft cannot be decided (409).
- **What the decision does.** The mapping worker's `rw` role:
  - records the decision: status, `decided_by` `user:<id>`, `provenance.reviewed_by` and `reviewed_at`;
  - resolves the version's review item, with the person as `resolved_by`;
  - on acceptance, starts the load (`TransformWorkflow`, as an auto-acceptance does).
- **Mapping Memory** (§6.4 step 7) records each accepted field as `(column name, stats signature, semantic type) →
  CBM field`, embedded by the mapping worker's local model (ADR-0060). It lives in the Control DB, a pgvector table
  keyed by organisation, so one organisation can opt out (G-05, later). It is written only behind a panel switch
  (`fuel_lines.mapping_memory`), and it holds metadata only.
- **Reading it** (P2-T8c): classification and field proposals use the nearest memories as one more signal.

## Consequences
- Every draft and every unmapped dataset now has an open item that says why. D-04 can list them before the
  Workbench exists.
- Items are written by one role (the mapping worker's `rw`) in the same transaction as the decision. They cannot
  disagree with the version's state, and a retry adds nothing.
- The payload duplicates a little of the version (entity, confidence), so D-04 needs no join into `mapping`.
  Versions are immutable, so the copy cannot drift.
- Resolving items is P2-T8b's job: until then, items stay open.

## Alternatives considered
- **Opening items in the workflow** (a separate activity after the decision). This adds a second write that could
  fail between the decision and the item. Doing both in one transaction keeps them together.
- **A random ID with a uniqueness rule on the payload.** A deterministic ID is simpler and needs no new index.
- **Deciding through data-api.** That would give data-api a writing role and a Temporal client, both of which it
  has avoided since Phase 0. Decisions are rare: control-api already starts workflows for the tenant, and it
  checks membership and permissions the same way.
- **Mapping Memory in each tenant DB.** §6.4 makes it cross-tenant, metadata only. Per-tenant copies could not
  serve the next tenant.
