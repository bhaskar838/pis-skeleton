# ADR-0063: Review items for mappings, and where people read and decide them
- Status: Accepted. P2-T8a built §1 to §3 (review items and the data-api routes that read them), P2-T8b1 the
  decisions of §4, P2-T8b2 the writing of Mapping Memory (§5) and P2-T8c its reading back (§5). Amended by ADR-0072:
  a person's acceptance replaces the dataset's live version instead of being refused (409)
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

### 4. Decisions (P2-T8b1)
- **Where a person decides.** data-api stays read-only (`<tenant>_ro`, no Temporal client). A decision goes
  through control-api: `POST /v1/mappings/{spec_id}/decision` with `accept` or `reject` (`mapping:approve`).
  - It runs `MappingDecisionWorkflow` on queue `mapping` and waits for its answer (`WorkflowStarter.execute`,
    30 s, the workflow's execution timeout too). The org, tenant and person come from the caller's membership.
  - Answers: 200 with the new status; 404 for a version that is not in the organisation's tenant DB (another
    organisation's included); 409 for a version a person cannot change or when another version is live; 503
    when no worker answered in time.
- **What a person may decide.** Accept a draft or an auto-accepted version (confirming it); reject a draft. A live
  version is not rejected here: its rows are in core, and undoing them is a replay's (P2-T11).
- **What the decision does** (`mapping.record_decision`, the mapping worker's `rw` role, one transaction):
  - records the decision: status, `decided_by` `user:<id>`, and `provenance.reviewed_by` and `reviewed_at` in the
    document (the trigger of tenant migration 0005 lets the provenance change);
  - resolves the version's review item, with the person as `resolved_by`;
  - writes `mapping.spec_accepted` or `mapping.spec_rejected` to the tenant's audit log, the person as actor.
  - A retry that finds the same person's same decision writes nothing and answers `decided`. So a request that
    timed out (503) is safe to send again, even if its decision was recorded just before the workflow ended.
  - Then `mapping.spec_decided` goes to the live channel, and the workflow starts the load of an accepted version
    (`TransformWorkflow`, ID `transform-<spec_id>`, `ALLOW_DUPLICATE_FAILED_ONLY`): a load that ran is not run
    again, and one that failed runs again.

### 5. Mapping Memory (P2-T8b2 writes it, P2-T8c reads it back)
§6.4 step 7: what people accept teaches the next mapping.
- **What is kept.** When a person accepts a version, each field that reads exactly one column becomes one row of
  `mapping_memory` (Control migration 0011):
  - the organisation, the version, the CBM entity and field;
  - the column's header as the file had it, and its semantic type;
  - a signature without values: the profile's type, the PII class, the format, and the shares of empty and of
    distinct cells;
  - the column's embedding (`vector(384)`, an HNSW cosine index) and the model that made it.
  A field over several columns, or over none (a constant), says nothing about one column and is not kept.
- **What is embedded.** The header as words and the semantic type, e.g. `mobile no (phone)`. The type stays out:
  it is in the signature, and with it columns of one type crowded together. On 17 renamed headers the nearest
  remembered column was the right one 17 times without the type and 14 times with it. The embedder is the
  classifier's pinned model (ADR-0060), so no new model ships.
- **Only a person's acceptance teaches.** Auto-accepted versions are not kept: the worker would otherwise learn
  from its own guesses and grow more sure of them. Confirming an auto-accepted version is a person's acceptance and
  is kept.
- **When.** `MappingDecisionWorkflow` runs `mapping.remember` (queue `mapping`) after it has started the accepted
  version's load. Its failure is logged and changes nothing else: the decision is recorded and the load runs either
  way. A retry, or the same person deciding again, writes nothing twice (`ON CONFLICT DO NOTHING` on the version and
  field). The workflow is new in this milestone and has never run anywhere, so it needs no `workflow.patched`.
- **Where.** The Control DB, with pgvector. pgvector is not a trusted extension, so `control_api.bootstrap` creates
  it as the admin, and the migration only checks that it is there. The table is org-scoped with forced row-level
  security:
  - the mapping worker's role may read and insert its organisation's rows, and may not change or delete one;
  - control-api's role may read and delete them (staff statistics, offboarding), and may not write;
  - the read-only and transform roles cannot read the table at all.
  Deleting an organisation deletes its rows.
- **Switch.** The panel's `fuel_lines.mapping_memory` (on by default) stops new rows and their use; rows already
  kept stay. One organisation's opt-out is G-05's (later).
- **No values.** Nothing kept or embedded is a cell value. The dataset's most frequent values, which its facts carry
  for prompts, are never read here. The tests check every value of the test files against what was kept.
- **Reading it back** (P2-T8c). `mapping.map_dataset` embeds each column of a new dataset the same way and asks
  `control_api.memory.recall` for the fields accepted before for columns at least 0.9 close (cosine):
  - **Near-identical headers only.** On a test set of 37 renamed headers against 16 remembered columns, the right
    remembered column scored 0.62 to 0.96 and the closest wrong one 0.61 to 0.87: at 0.85, 7 right ones pass and 1
    wrong one; at 0.9, 2 right ones and no wrong one. Identical headers score about 1.0. Memory therefore catches the headers an organisation keeps using, the ones its own files repeat
    every month, and leaves loose resemblance to the classifier's similarity (ADR-0060).
  - **As a name score.** The classifier reads a recalled field as a learned synonym for the column: it scores the
    similarity where the header's words score less, and the type must still fit. It never takes a column from a
    field whose name matches better. The match then counts in the entity's score, the rule draft writes its
    expression as for any match, and the draft (which the model sees) carries it. A note on the version says which
    fields came from memory and whose acceptance it was, for the reviewer.
  - **Confidence.** A field's confidence is its score. The organisation's own identical header gives 1.0. Another
    organisation's counts 0.9 of its similarity, below τ_auto's default, so a version that rests on it waits for a
    person. The calibration (ADR-0061) was measured without memory; the corpus has none, so the benchmark is
    unchanged, and memory's effect on the confidence is measured once real acceptances exist.
- **Other organisations' memories** (§6.4: cross-tenant, metadata only). The mapping worker's role cannot read
  other organisations' rows. It calls `mapping_memory_shared` (Control migration 0012), a `SECURITY DEFINER`
  function that:
  - runs as the table's owner (the migrating role, which no service logs in as), which one more policy lets read
    every row; row-level security stays forced, and only this function reads that way;
  - reads every organisation's rows except the caller's, for the same embedding model;
  - answers with the entity, the field, the best similarity and the number of organisations, never a header, an
    organisation or a version;
  - counts a field only when at least `fuel_lines.mapping_memory_shared_orgs` other organisations accepted it for
    a column that close (default 3; never fewer than two, whatever the panel says; 0 turns sharing off).
  So one organisation's habits or mistakes, or a deliberate attempt to steer others, need several organisations
  to agree before they count, and no answer can be traced to one organisation. Only the mapping worker's role may
  run the function.
- **Few-shot examples in the prompt** (§6.4's wording) are not added yet: recalled fields reach the model through
  the rule draft it already sees. Showing them as examples needs a new prompt version, and judging it needs a new
  recorded run of the model, which is billed (ADR-0061). That is left to the founder (open question P2-Q6).

## Consequences
- Every draft and every unmapped dataset now has an open item that says why. D-04 can list them before the
  Workbench exists.
- Items are written by one role (the mapping worker's `rw`) in the same transaction as the decision. They cannot
  disagree with the version's state, and a retry adds nothing.
- The payload duplicates a little of the version (entity, confidence), so D-04 needs no join into `mapping`.
  Versions are immutable, so the copy cannot drift.
- Items are resolved by a person's decision (P2-T8b1) or by an auto-acceptance. A `dataset_unmapped` item stays
  open until the Workbench can map the dataset by hand (P2-T13b).
- control-api now waits on a workflow for the first time. Decisions are rare and short; if the mapping worker is
  down, a person sees 503 and nothing waits in a queue to surprise them later.
- Remembering adds a few hundred milliseconds to that wait (embedding a version's columns on the CPU). When the
  Control DB is unavailable it adds up to the activity's two attempts, and a person may then see 503 for a decision
  that was made. Deciding again is safe.
- The Control DB now needs pgvector in every environment. The dev and test image (`pgvector/pgvector:pg16`) has
  it, and Amazon RDS for PostgreSQL supports it.

## Alternatives considered
- **Opening items in the workflow** (a separate activity after the decision). This adds a second write that could
  fail between the decision and the item. Doing both in one transaction keeps them together.
- **A random ID with a uniqueness rule on the payload.** A deterministic ID is simpler and needs no new index.
- **Deciding through data-api.** That would give data-api a writing role and a Temporal client, both of which it
  has avoided since Phase 0. Decisions are rare: control-api already starts workflows for the tenant, and it
  checks membership and permissions the same way.
- **Mapping Memory in each tenant DB.** §6.4 makes it cross-tenant, metadata only. Per-tenant copies could not
  serve the next tenant.
- **Remembering inside `mapping.record_decision`.** Then a Control DB failure would fail the decision's activity
  after the decision was recorded, and the workflow would end before it started the load. As its own activity
  after the load starts, remembering cannot hold anything up.
- **Remembering auto-accepted versions too.** That gives more rows sooner, but they would be the worker's own
  output fed back to it. Only a person's acceptance is evidence.
- **A lower recall bar** (0.8, say). It would catch more renamed headers, but the test set shows wrong fields as close
  as right ones there. The classifier's entity similarity already covers loose resemblance.
- **Reading other organisations' rows through row-level security** (a policy for the mapping role). The worker would
  then see their headers. The function answers with fields and counts only.
