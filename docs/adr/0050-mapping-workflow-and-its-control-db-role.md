# ADR-0050: The mapping workflow, its worker and its Control DB role
- Status: Accepted (P2-T6a2). Amended by ADR-0062 (P2-T7b): every new version is stored as a draft, dry-run on the
  transform worker, then accepted when it may be
- Date: 2026-12-08
- Spec references: §6.4 (the mapping steps), §8.6 (least privilege); Phase 2 plan D3 (the gateway), D8 (the mapping
  flow, τ_auto); ADR-0021 (basic profiles), ADR-0047 (the transform worker and its role), ADR-0048 (the Model
  Gateway), ADR-0049 (the mapping proposals)

## Context
ADR-0049 settled how a profiled dataset becomes a proposal and a decision, as plain functions. Milestone A also
needs:
- a workflow that runs those functions and stores the result;
- a worker for queue `mapping` with credentials no wider than the job;
- τ_auto as a panel setting;
- the ingest workflow starting the mapping after profiling;
- an accepted version starting the load.

Re-mapping a dataset that already has a version belongs to the Mapping Workbench (P2-T13b). Review items and
Mapping Memory belong to P2-T8.

## Decision
### 1. `MappingWorkflow` on queue `mapping`
- **Who starts it.** The ingest workflow starts one per profiled dataset, with ID `mapping-<dataset_id>`, and does
  not wait for it. A file is ingested whatever its mapping becomes.
  - The profile activity now returns the IDs of the batch's datasets that have a profile (`dataset_ids`). That
    includes datasets an earlier attempt profiled.
  - The ingest workflow guards the new step with `workflow.patched("map-datasets-v1")`, so runs started before it
    replay unchanged.
- **One activity**, `mapping.map_dataset`. The workflow makes the new version's ID (`workflow.uuid4()`) and passes it
  to the activity. An attempt that stored the version before its worker died therefore finds it again instead of
  writing a second one.
- **Retries.**
  - `MappingRefused` is not retried: the dataset or the organisation has to change first.
  - While the model's provider is unavailable the activity fails as `ModelUnavailable` and is retried, up to four
    attempts. The last attempt does not wait for the model: it uses the rule draft, with a note.
- **The load.** A version this run auto-accepted starts `TransformWorkflow` (queue `transform`, ID
  `transform-<spec_id>`), which this workflow does not wait for. A draft waits for a person; the Workbench starts
  the load when it accepts one.

### 2. What the activity does
1. **The tenant DB** (as `<tenant>_rw`):
   - A dataset that already has a version gets that version back, with `created` false. Nothing is proposed again
     and nothing is superseded. The plan's "superseding the earlier live version" waits for re-mapping (P2-T13b).
   - Otherwise it reads the dataset's facts: the committed dataset, its basic profile and its columns' profiles. A
     dataset without them is refused.
   - The profile's minimum and maximum are not read: they are values from the file (D6).
2. **The locale**: the organisation's country and the books' currency from its business profile.
   - The currency is optional in Business Profile v1. Without it, an amount column with no currency column next to
     it gets no rule. A note says so, and the column stays in `attributes`.
   - This changes ADR-0049's rule draft, which assumed a currency.
3. **Rules, then the model** (ADR-0049). The model is not asked when LLM processing is off for the organisation or
   the platform, or `self_hosted_only` (no such provider yet, F2). Those are choices, so they leave no note.
   Otherwise, each way the model can fail leaves the rule draft with a note:

   | Failure | What happens |
   |---|---|
   | No route in the organisation's region | the rule draft, with the panel's reason |
   | Refused, an answer that does not fit, or a provider that refused the request | the rule draft, with the gateway's message (no prompt or answer text) |
   | Provider unavailable | the activity fails and is retried; the last attempt uses the rule draft |
4. **The decision** (`spec.choose`) against τ_auto, from two panel settings:
   - `fuel_lines.auto_accept` (on): off means every proposal waits for a person.
   - `fuel_lines.auto_accept_percent` (90, from 50 to 100).
5. **Storing.**
   - The version is inserted with `ON CONFLICT DO NOTHING`. Any unique rule may fire: the version number, the ID or
     one live version per dataset. If another writer got there first, its version is returned.
   - An auto-accepted version is decided at once by `mapping-worker`.
   - The tenant's audit event `mapping.spec_proposed` is written in the same transaction. It records the
     proposer, the confidence, the dry run's problems and the reviewer's notes; notes name entities, fields and
     columns, never values.
   - `mapping.spec_proposed` then goes to the organisation's live channel.
6. **Nothing to map.** When no column names a field of any entity, or neither proposal is a valid spec, nothing
   is stored. The result is `UNMAPPED` with the notes, and `mapping.dataset_unmapped` goes to the live channel.

### 3. The Control DB role `dcs_control_mapping`
`control_api.bootstrap` creates it with the other roles (`DCS_CONTROL_MAPPING_PASSWORD`). Control migration 0008
grants it the following, each table's org-scope policy still applying on top:

| Table | Granted | Why |
|---|---|---|
| `tenant_key`, `credential` | read | the tenant's `rw` password, as for the transform worker; a restrictive policy keeps every other kind of credential out |
| `platform_setting` | read | panel values only; sealed secrets stay out (`ConfigRegistry(values_only=True)`) |
| `org` | read `id`, `tenant_id`, `country`, `region`, `business_profile` | the model's route and the locale; not the name, slug, plan or creator |
| `membership` | read `org_id`, `user_id`, `status` | the columns `org`'s row policy reads (its `EXISTS` runs as the reader) |
| `consent_record` | read | the organisation's `llm_processing` choice |
| `llm_call` | read and insert | the meter; insert-returning needs the read; never update or delete |

`control_api.tenant_rw.TenantRw` now holds the `rw` connection both workers use. It reads the sealed credential
and checks that its AAD names the tenant asked for. The transform worker's own copy is gone.

### 4. The worker
- It is the only process with the gateway (D3).
- Its provider is a deployment setting, `DCS_LLM_PROVIDER`:
  - `fake` (the default): the dev and CI model, which echoes the rule draft;
  - `bedrock`: the panel's mapping model in the organisation's region, with the container's AWS credentials.

  The model, its prices and the platform switch stay panel settings.
- It needs no object store: it reads profiles, never rows.
- It runs up to eight mappings at once; they mostly wait for the model.

## Consequences
- **Milestone A runs end to end in dev and CI, at no model cost.** Upload the members sheet, and the ingest
  profiles it and starts the mapping. With the fake model, the mapping auto-accepts person plus membership and
  starts the load, and core rows appear. The integration test does the same against real databases.
- **A dataset is mapped once.** Mapping it again (after a CBM change or a better model) needs the Workbench's
  re-map, which writes a new version and supersedes the live one.
- **An `UNMAPPED` dataset leaves only its live event and the workflow's result.** P2-T8 adds review items for it.
- **The insert-returning read on `llm_call`** lets the worker read its organisation's metered calls. That is the
  same organisation's data, in its scope.

## Alternatives considered
- **The workflow waits for the load:** a long load would hold the mapping open, and a failed load would fail a
  mapping that succeeded. The two have their own IDs and histories instead.
- **Read the business profile's currency from the region:** a region is not a country, and a country is not the
  books' currency. A missing currency is left for a person, with a note.
- **Grant `org` and `membership` in full:** the worker needs five columns of one and three of the other.
- **A `MappingRefused` for an organisation without consent:** a deliberate choice to keep data from models is not
  an error. The rules still map the dataset.
