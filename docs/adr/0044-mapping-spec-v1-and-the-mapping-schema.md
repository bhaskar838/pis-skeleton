# ADR-0044: Mapping Spec v1 and the tenant `mapping` schema
- Status: Accepted (P2-T9a). Mapping Spec v2 (unpivot, lookups) is ADR-0065; TPS versions are written by
  ADR-0068; a version carried from another (`carried_from`, tenant schema 0017) is ADR-0120
- Date: 2026-12-08
- Spec references: §6.4 (the Mapping Spec, "versioned per raw dataset, with status `DRAFT | AUTO_ACCEPTED |
  ACCEPTED | REJECTED | SUPERSEDED`"), §6.5 (the Tenant Pipeline Spec), §17.2 (the example), §0 rule 4 (LLM output is
  a spec, never code); Phase 2 plan D4 (no LLM on the execution path) and D8 (the mapping flow); ADR-0042 (the CBM
  field dictionary), ADR-0043 (the Transform DSL)

## Context
The mapping worker (P2-T6a) proposes how a raw dataset maps onto the CBM, a person may change and accept the proposal,
and the transform worker (P2-T9b) compiles the accepted version and loads it. Three parties write the same document
at different times, and every load must say which version produced it. The document needs a contract that every
party checks. The database needs to keep each version as written and record who decided what. The build needs to
prove that the model's output only ever reaches execution as a checked document, never as code.

## Decision
### 1. The contract: `contracts/mapping_spec.v1.json`
- §17.2's example, in JSON (`$id` `urn:dcs-pis:contract:mapping_spec:v1`, draft 2020-12, no extra properties at any
  level). Required: `mapping_spec_version` ("1.0"), `dataset_id`, `target_entity`, `version` (≥ 1), `status`,
  `source_pk`, `fields`, `provenance`. Optional: `also_creates`, `confidence`, `row_filters`, `child_mappings`.
- `dataset_id` is the registry's id (`raw_registry.raw_dataset.id`, a UUID). §17.2 shows a short display id
  (`rds_7f2a`).
- Every value is a Transform DSL expression (ADR-0043): a string of 1 to 2,000 characters. The contract does not
  parse it; `dcs_dsl` parses and type-checks each expression against its field's type before a spec is saved as a
  candidate (P2-T6a) and again before it is compiled (P2-T9b).
- `fields` (and each child mapping's `fields`) map 1 to 200 names to `{expr, confidence?, decided_by?}`. A name is a
  CBM field (`^[a-z][a-z0-9_]{0,62}$`) or `attributes.<key>` for a column kept as an attribute.
- `provenance.proposer` says who wrote the proposal: `llm:<model>:<prompt>@<version>`, `template:<name>@<version>`,
  `rules:<version>` or `user:<id>`. `reviewed_by` and `reviewed_at` come together, and a person's decision
  (`ACCEPTED`, `REJECTED`) requires them. `AUTO_ACCEPTED` is the platform's decision (τ_auto and a passing dry-run)
  and has none.
- `child_mappings` and `also_creates` name the same entities, and the target entity is not one of them.

`dcs_contracts.mapping_spec.mapping_spec_errors(doc, dictionary=None)` runs the schema, then the checks the schema
cannot express (the child mappings). Given the CBM field dictionary (ADR-0042), it also checks the references:
- the entities exist;
- each field is the entity's own, a common field, or an attribute;
- a live status (`AUTO_ACCEPTED`, `ACCEPTED`) maps every required field of the target and of each child.

An error is a JSON pointer and a reason, never the value (a value may be a customer's data). There are at most 20
errors. `validate_mapping_spec` raises them together.

### 2. `mapping.mapping_spec`: one row per dataset and version (tenant migration 0005)
- Columns: `id`, `dataset_id` (a foreign key to the registry), `version`, `status`, `target_entity`, `spec` (the
  document), `cbm_version`, `proposed_by`, `compiled` (the SQL the transform worker compiled from it), `created_at`,
  `decided_at`, `decided_by`. `(dataset_id, version)` is unique.
- The columns that repeat the document must agree with it (`mapping_spec_matches_document`): status, version, dataset,
  target entity and proposer. `decided_at` and `decided_by` come together (`mapping_spec_decided`).
- A version is immutable (trigger `mapping_spec_immutable`). Only the status, the review in `spec.provenance`, the
  decision and `compiled` change. Anything else is a new version.
- Status moves forward only:

  | From | To |
  |---|---|
  | `DRAFT` | `AUTO_ACCEPTED`, `ACCEPTED`, `REJECTED`, `SUPERSEDED` |
  | `AUTO_ACCEPTED` | `ACCEPTED` (a person confirmed it), `REJECTED`, `SUPERSEDED` |
  | `ACCEPTED` | `SUPERSEDED` |
  | `REJECTED`, `SUPERSEDED` | none |

- At most one live version per dataset (`mapping_spec_live_uq`, a partial unique index). A new version goes live in
  one transaction: the old one becomes `SUPERSEDED`, then the new one is accepted.
- The worker role (`_rw`) cannot `DELETE` or `TRUNCATE` the table, so history is kept. Readers (`_ro`) only read.

### 3. `mapping.tps_version`: the Tenant Pipeline Spec, one row per version
`version` (`major.minor.patch`), `hash` (`sha256:<hex>` of the canonical TPS), `cbm_version`, `tps` (the document),
`reason`, `created_by`, `created_at`, `is_current`. Only `is_current` changes (trigger `tps_version_immutable`). At
most one row is current (`tps_version_current_uq`), so a change of the current version is two updates in one
transaction. Workers cannot delete rows.

### 4. The DSL helpers live in the tenant database
Migration 0005 writes out the 28 `mapping.dsl_*` functions that `dcs_dsl.install(postgres("mapping"))` generated. A
tenant's helpers therefore change only through a tenant migration, not with a worker's release. A released helper
keeps its body: compiled specs call helpers by name, and a replay must give the same rows. A new body gets a new name
and a new revision that installs it, and the old helper stays for older specs. `dcs_dsl`'s `test_migrations` fails
when a current helper is not in the migrations exactly as compiled, or when a revision gives a name a second body.

### 5. No LLM on the transform or data path (plan D4)
An import-linter contract in `pyproject.toml` ("No LLM on the transform or data path (D4)") forbids `dcs_dsl` and
`data_api` from importing `dcs_model_gateway`, `anthropic` or `openai`. Every first-party package is a root, so an
import through another of our packages is caught as well. The transform worker joins the sources in P2-T9b. Bedrock's
runtime is reached through boto3, which these packages may import for S3 and KMS, so the import graph cannot see it;
`tests/security/test_llm_boundary.py` looks for the `bedrock-runtime`, `bedrock-agent-runtime` and `bedrock-mantle`
client names in the same packages, reading the source list from the contract. `lint-imports` runs in `make lint`, in
CI (python-quality) and in the build server's gate. The model's output reaches execution only as a Mapping Spec that
passed the contract and the DSL checker, and is compiled by code that cannot call a model.

## Consequences
- The mapping worker writes `DRAFT`, then decides in one update: status, `spec.status`, the review and `decided_*`
  together, because the check constraint compares them.
- `SCHEMA_VERSIONS` gains `"0005": "0.4"`. `TenantMigrateWorkflow` rolls it out to existing tenants as before.
- The database checks that the columns agree with the document, not the document's shape: the API and the workers
  validate against the contract before writing. A field-level change to the contract is a v2 (new file, new ADR).
- `compiled` is written only by the transform worker, from the DSL compiler's output.
- Adding a package to the execution path means adding it to the import-linter contract. The boundary test then scans
  it too.

## Alternatives considered
- **An append-only table of decisions next to immutable spec rows**: every "live spec for this dataset" read becomes
  a join over the latest decision. The trigger and the partial unique index give the same guarantees on one row.
- **Validating the JSON in Postgres (`pg_jsonschema`)**: one more extension in every tenant database and a second
  validator to keep in step with `dcs_contracts`. The writers validate, and the database checks what the rows
  depend on.
- **Installing the helpers when a worker starts**: a tenant's helpers would follow whichever worker version ran
  last, and the same compiled spec could load different rows after a deploy.
- **Code review only for the LLM boundary** (the plan's rejected option): review misses an indirect import. The linter
  follows the whole import graph on every build.
