# ADR-0073: The Workbench's live dry run, and where its preview lives
- Status: Accepted (P2-T13b2b). Builds on ADR-0062 (dry runs on sample rows), ADR-0069 (protected fields),
  ADR-0071 (the Workbench's reads) and ADR-0072 (edits)
- Date: 2026-12-11
- Spec references: §12 D-03 (live dry-run preview), §10 (`POST /v1/mappings/{datasetId}/dry-run`), §0 rule 5
  (values stay in the tenant's own stores); Phase 2 plan D11, P2-T13b2b

## Context
The Mapping Workbench (D-03) shows what a mapping a person is writing would do, before it is saved: the sample's
rows before and after, and the dry run's four assertions (ADR-0062). Plan D11 put this "in data-api on a cached
1,000-row sample", under 3 s.

Three things stand in the way of running it in data-api:
- **Keys.** A preview shows protected fields as core would hold them: a secret field as its hint, an employee's
  personal fields as pseudonyms (ADR-0069). Those need the tenant's derived keys. Only the transform worker's Control
  DB login reads tenant keys; data-api's must not.
- **data-api never writes**, and a dry run of a v2 spec stages its lookups' Bronze into DuckDB, as the transform
  worker already does for every dry run.
- **Values never travel through a workflow** (ADR-0062 §3). A preview is values, and the summary holds amount
  totals, which ADR-0062 also keeps out of Temporal's database.

## Decision
### 1. The run is the transform worker's, on queue `dry-run`
- **Route.** `POST /v1/mappings/{dataset_id}/dry-run` (control-api, `mapping:write`) takes `{spec}`, the same
  `EditableSpec` as an edit (ADR-0072, at most 256 KiB).
- **Workflow.** It runs `MappingTrialWorkflow` on queue `dry-run` and waits up to 30 s. The ID is
  `mapping-trial:<tenant>:<preview_id>`, with the preview ID made by control-api.
- **Activity.** `transform.trial` has a 25 s limit and two attempts; a refusal is not retried.
- **Building the document.** The activity makes what the person wrote into a whole document: a draft of the
  dataset, version 1, proposed by `user:<id>`. It compiles that with `dcs_transform.prepare_document(...,
  trial=True)`, the code a load uses, and runs `dry_run` over the panel's sample with `PREVIEW_ROWS` (20) rows
  before and after, using the tenant's keys.
- **No writes beyond the preview.** Nothing is stored as a version, and nothing is loaded.
- **Outcomes:**
  - `ran`: whether it passed, the sample's size, the failed assertions' reasons (as `DryRunResult`'s: names,
    counts and shares, no values) and the preview's ID;
  - `not_found`: 404, for a dataset that is not a committed one of this organisation;
  - `invalid`: 422 with the compiler's problems, or Bronze over the panel's size limit.

  No answer in time, or no worker, is 503.

### 2. The preview stays in the tenant's database
- **Table.** Tenant migration 0013 adds `mapping.dry_run_preview`: `id`, `dataset_id`, `requested_by` (`user:<id>`),
  `created_at`, `summary` and `rows`, the before/after rows and their quarantine codes.
- **Grants.** `<tenant>_rw` may insert and delete, but not update. `<tenant>_ro` reads.
- **Retries.** The worker writes the row in its own transaction. A retried attempt finds the row and answers from
  it.
- **Read route.** `GET /v1/mappings/{dataset_id}/previews/{preview_id}` (data-api, `mapping:read`) serves the summary
  and the rows. Only the person who asked can read it (data-api's `RequestTenant.user_id`), only under its own
  dataset, and only for an hour (`PREVIEW_TTL`). Anyone else, or later, gets 404.
- **Clean-up.** Each new preview deletes the tenant's previews older than an hour, so no scheduled job is needed.
- **Values.** These rows are the only cell values the mapping routes return. They are the tenant's own, in the
  tenant's own database, shown as core would hold them.

### 3. Plan D11 amended
The live dry run runs in the transform worker, with control-api starting it and data-api serving the preview. It
does not run in data-api. The 1,000-row sample is the panel's `fuel_lines.dry_run_sample_rows`, as for every dry run.
It is read from Bronze each time, not cached: one part's download and a DuckDB run.

## Consequences
- The Workbench makes two calls: the dry run (control-api), then the preview (data-api) when the person opens it.
- A busy `dry-run` queue slows the Workbench's preview, so it shares the queue's `DRY_RUNS_AT_ONCE` with new
  versions' dry runs. A version's dry run is short too.
- The time for 1,000 rows is measured by `test_a_live_dry_run_of_a_thousand_rows_answers_in_seconds` (the bound
  there is 9 s against a busy runner; the gate's goal is 3 s).

## Alternatives considered
- **In data-api, as D11 said.** No workflow, but data-api would need tenant keys and DuckDB staging of lookups.
  Without keys, it could not show protected fields as core holds them.
- **The preview in the workflow's result.** No table, but values would sit in Temporal's database (ADR-0062).
- **The preview in Redis.** It expires by itself, but values would leave the tenant's database, and data-api would
  need a second store to read.
- **Save the edit, then dry-run the version.** No new route, but every keystroke-level change would become a stored
  version.
