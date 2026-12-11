# ADR-0072: Workbench edits, and replacing a live version
- Status: Accepted (P2-T13b2a). Builds on ADR-0044 (spec versions), ADR-0062 (dry runs), ADR-0063 (review items and
  decisions), ADR-0068 (TPS and replay) and ADR-0071 (the Workbench's reads)
- Date: 2026-12-11
- Spec references: §10 (`PUT /v1/mappings/{datasetId}`), §12 D-03 (accept / edit / reject), §6.5 (Mapping Specs are
  versioned and immutable), §0 rule 4 (LLM output is a spec only); Phase 2 plan P2-T13b

## Context
Until now, versions came only from the mapping worker, and a person could only accept or reject them. Two gaps
remained before the Workbench could work:

1. **A person cannot write a version.** §12 D-03 promises "edit". Edits must become versions too, because a version
   is immutable once stored (ADR-0044).
2. **A live version cannot be replaced.** Accepting a draft while another version of its dataset was live answered
   409 `mapping-live-version` (ADR-0063). The note on P2-T6a2 left "superseding" to the Workbench.

Two constraints apply:
- control-api never opens a tenant database. Writes go through the mapping worker, as decisions already do.
- A version that replaces another may compute different IDs or fields. If the new version were simply loaded over
  the old one's rows, a source key computed differently would leave the old rows in place beside the new ones.

## Decision
### 1. An edit is a new draft version
`PUT /v1/mappings/{dataset_id}` (control-api, `mapping:write`) takes two things:
- **`base_version`**: the version the person edited (0 for a dataset with none).
- **`spec`**: what a person writes. That is the target, children, row filters, unpivot, lookups, key and fields.
  Any other key is refused (422).

The body is at most 256 KiB. It runs `MappingEditWorkflow` on queue `mapping`, and the API waits up to 30 s, as for
decisions. Its activity, `mapping.save_edit`:
1. **Finds the dataset.** It must be committed and in the caller's tenant (from the membership). Otherwise:
   `not_found`, 404.
2. **Checks the base.** If the dataset's latest version is no longer `base_version`, the answer is `conflict`: 409
   `mapping-changed`, with `latest_version`. Two people editing the same mapping cannot overwrite each other. The
   second one reloads.
3. **Makes the document** (`edits.edited`). The worker sets the dataset, the next version number, `DRAFT`, and
   `provenance.proposer = user:<id>`. It also sets each field's confidence and `decided_by`:
   - a field whose expression is unchanged from the base keeps what the base said about it;
   - a new or changed field gets `decided_by: user:<id>` and no confidence.

   Nothing the request says about either is kept, so a client cannot claim a confidence or another person's name. A
   person's version has no overall confidence.
4. **Compiles it** with `dcs_transform.prepare_document` (`trial`): the same contract, CBM and column checks a load
   makes. If it fails, the answer is `invalid`: 422 `mapping-invalid`, with the compiler's `problems` (spec paths
   and rules).
5. **Stores it** (`store.save`) as the next version, with its audit event `mapping.spec_edited`. The insert is
   guarded by the version's uniqueness, so a concurrent save becomes a `conflict`.

A retried activity finds the version stored under the ID the workflow made, and reports it saved.

The edit workflow then starts `MappingCheckWorkflow` (ID `mapping-check-<spec_id>`) and does not wait for it. That
workflow dry-runs the draft on queue `dry-run` and calls `mapping.decide_version`. A person's edit is never
auto-acceptable, so it stays a draft. Its review item gives the reason `edited`, not `not_auto_acceptable`. Someone
with `mapping:approve` accepts it in the review queue or the Workbench. The person who edited may be the same person,
if their role allows both.

### 2. Accepting a version replaces the live one
When a person accepts a version (`store.record`) and another version of the dataset is live (`AUTO_ACCEPTED` or
`ACCEPTED`), one transaction does all of this:
- the live version becomes `SUPERSEDED`;
- its audit event `mapping.spec_superseded` names the version that replaced it (`by`);
- the new version becomes `ACCEPTED`;
- the TPS gets its new version (ADR-0068).

`DecisionResult` and the API's answer name the replaced version (`superseded`). A retried decision reads the replaced
version back from the audit event, so a retry gets the same answer.

Automatic acceptance never replaces anything. A version the mapping worker would accept still waits while another is
live (`live_version` in its review item). A model never replaces a mapping a person or an earlier run made live.

### 3. Core is rebuilt, not loaded over
After an acceptance that replaced a version, `MappingDecisionWorkflow` does not start the new version's load. It
starts `ReplayWorkflow` (ID `replay-after-<spec_id>`, actor `user:<id>`, `from_batch` = the dataset's batch). The
replay rewinds every core row written by that batch and later ones, then loads those batches again with the live
mappings, in one transaction (ADR-0068). Core then holds exactly what the new version computes:
- rows only the old version wrote are gone;
- other datasets in those batches are rebuilt with their own unchanged mappings.

An acceptance that replaced nothing starts the load, as before.

## Consequences
- The 409 `mapping-live-version` answer to a person's acceptance goes away. Workers from before this change could
  still give it, so control-api keeps the mapping.
- A replay holds the tenant's replay lock, and loads wait for it. For the data sizes of Phase 2 this takes seconds to
  minutes. A tenant with years of batches after the dataset's batch pays for rebuilding them all. Narrowing the
  rewind to one dataset's rows would be a different replay rule (ADR-0068), so it is not done here.
- Specs, including a person's literals in expressions, travel in the edit workflow's input. Their literals are
  labels a person typed, such as an enum map or a total's label, not rows from the file. Dry runs keep their values
  out of workflows, as before (ADR-0062).
- The live dry run of an unsaved edit, with its preview, and the TPS routes (`GET /v1/tps`, replay, restore) are
  P2-T13b2b and P2-T13b2c.

## Alternatives considered
- **Load the new version over the old one's rows.** Rejected: a changed key expression, or a field no longer mapped,
  would leave stale rows in core.
- **Edit the draft in place.** Rejected: versions are immutable (ADR-0044), and a person's edit of a model's draft
  should stay visible as a separate version in the history.
- **Let an auto-acceptance replace a live version.** Rejected: what a person made live must not change without one.
