# ADR-0120: A stream's later batches keep its mapping (carried versions)
- Status: Accepted (P4-T7a2). Builds on ADR-0044 (the `mapping` schema; tenant schema 0017 widens its immutability
  trigger), ADR-0062 (the dry run), ADR-0063 (review items), ADR-0067 (mapping templates), ADR-0068 (TPS versions
  and replay; amended by §5 and §6), ADR-0072 (a person's acceptance replaces the live version), ADR-0117 (the
  acquire worker) and ADR-0119 (a stream's dataset has the same name in every batch). Departs from plan D9's wording
  in two places (§2, §3)
- Date: 2026-12-19
- Spec references: §6.4 (Mapping Specs, versioned per raw dataset), §6.5 (the Tenant Pipeline Spec), R7 (no model
  where the data is known); Phase 4 plan D9

## Context
Every API sync gives each stream that had something new a dataset of its own (ADR-0117), named alike in every batch
(ADR-0119). Each dataset needs a Mapping Spec version before it loads, and the mapping step makes one per dataset:
a template's, else the rules' and the model's. An hourly sync would then ask the model, and for anything not
confident a person, every hour, and every new live version would make a new TPS version. Plan D9: a stream's later
batches keep its accepted mapping.

## Decision

### 1. A carried version
A later dataset of an API stream gets a copy of its stream's mapping as its own version. Tenant schema 0017
(CBM 0.16) adds `mapping.mapping_spec.carried_from`: the version copied (a foreign key; never the version itself;
fixed once written, as everything but the status and the provenance is). The copy's document is the original's
with its own dataset ID, version and status, and a provenance holding the original's proposer only; `proposed_by`
is the original's too.

The version a dataset may copy is its stream's **root** (`dcs_transform.carry.root`): the newest live version that
is not itself carried, among the datasets of the same source and stream from committed API batches extracted no
later than its own. A file's dataset carries nothing: a file is mapped on its own, as before. A copy is never a
root, so every copy names a version that a template, the mapping step or a person decided.

### 2. Not `carried:<spec ID>` in the provenance
The plan says the copy's provenance is `carried:<spec ID>`. The Mapping Spec contract allows a proposer of
`llm:`, `template:`, `rules:` or `user:` only, and the tenant schema requires the `proposed_by` column to equal it.
A contract version for something a column can hold was not worth it: `carried_from` says what was copied, and the
provenance keeps who wrote what the copy computes.

### 3. When a dataset may carry: the columns its mapping needs
The plan says "while the schema is the same or only adds columns". An API batch's Bronze has only the fields its
records hold (ADR-0116 §7): an hour's three payments, none of them refunded, have no refund columns. Requiring the
first batch's columns would send most hourly batches to review. So a dataset carries when it has what the mapping
cannot do without (`carry.needs`): the columns of its source key, of its unpivot, and of the required fields of its
target and of each child it writes. A column that only optional fields read may be missing: a carried version
compiles `sparse` (`compile_spec(sparse=True)`, `compiler.absent_columns`), and a missing column reads as null.

A dataset that lacks a column its stream's mapping needs is mapped afresh (a template, the rules, the model) and
waits for a person whatever its confidence, with a note naming the columns. Drift proper, comparing a stream's
schemas, is P7's.

### 4. A carried version is accepted as any draft is
The mapping worker carries first, before any template (`map_dataset`): the copy is stored as a draft
(`store.insert_carried`) with its audit event `mapping.spec_carried` (the dataset, the version and the version
copied) and the live event `mapping.spec_proposed`. It is auto-acceptable while `fuel_lines.auto_accept` is on; the
threshold does not apply, since the root was accepted already, but the switch does ("every proposal waits in the
Mapping Workbench"). The transform worker dry-runs it (sparse), and `decide_version` accepts it when the dry run
passed and the root is still live; a root replaced in the meantime sends the copy to review
(`not_auto_acceptable`). No model is asked and no template is read.

### 5. The TPS leaves carried versions out
`tps.live` leaves out every carried version: a copy computes what its root computes, so a sync's later batches do
not change the TPS, and recording it after a carried version goes live writes nothing. Replays load every live
version, the carried ones too (`replay._plan`, unchanged), and core rows from a copy carry the current TPS version,
which names its root.

### 6. Copies follow their root
When a root is replaced or taken out, each live version carried from it follows, in the same transaction
(`carry.follow`): it is superseded and carried again from the replacement (live at once, decided by whoever
replaced the root), or, when there is none, from its stream's root as it is then (`carry.again`).
- **A person's acceptance** (`mapping_worker.store.record`): the replaced version's copies carry the accepted one.
  The replay that the decision starts from the dataset's batch (ADR-0072) covers them: copies are always of later
  batches.
- **A restore** (`tps.restore`): the copies of each superseded version follow its replacement; an API dataset whose
  own version the restore takes out carries its stream's root again, as it did before it had a mapping of its own.

A copy that lacks a column its new root needs is not mapped afresh: its rows go to quarantine for the missing key or
required field, where people see them, instead of leaving core.

### 7. What stays as it was
data-api does not show `carried_from`: in the Workbench a copy is a version like any other. Datasets mapped while
their stream had no live version keep their own drafts. Mapping Memory keeps only versions a person accepted (a copy
that follows its root is `AUTO_ACCEPTED`, so it is never remembered).

## Consequences
- An hourly sync asks no model and no person, and adds no TPS version, while its stream's data keeps its shape.
- A vendor that renames a field a mapping needs sends that stream's next dataset to review, with the columns named.
- A replacement root that needs a column its copies lack quarantines their rows; the dry run of the replacement
  says nothing about them, since it runs over its own dataset.

## Tests
- Unit: `carry.needs` and `carry.document`; a sparse compile and its absent columns; the mapping worker carrying,
  falling back to review, refusing a copy whose root was replaced and moving copies on a person's acceptance.
- Integration: tenant schema 0017; carry, follow, restore and replay in a real tenant database
  (`dcs_transform/tests/test_replay.py`); the Razorpay journey from the cassettes through the loader, the DRP and
  the assessment offering Revenue by Month, then a second sync's payments carried without a TPS version
  (`tests/connector_templates`).
