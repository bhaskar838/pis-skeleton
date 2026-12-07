# ADR-0041: The CBM as code, and its generator
- Status: Accepted (P2-T2a)
- Date: 2026-12-08
- Spec references: §6.3 (the CBM "is defined once in `packages/py/dcs_cbm/` as Pydantic models, which generate (a)
  Alembic migrations for `core`, (b) the JSON field dictionary for mapping, (c) the `engine_api_v1` views, and (d) TS
  types for the UI"; common columns; money; governance: additive within a major version), §8.6 (sensitive
  identifiers encrypted per field and kept out of `engine_api`), §11.2 (`core`, `core_quarantine` "mirror tables of
  rejected rows + reason codes", `engine_api_v1` "explicit column lists; no PII columns"); Phase 2 plan D1, D9, D12;
  ADR-0002 (database per tenant), ADR-0018 (tenant upgrades), ADR-0042 (the field dictionary contract)

## Context
Phase 2 maps every dataset onto one fixed model, the Canonical Business Model. Four things must describe that model:
the tenant tables, the field dictionary the mapper reads, the views sandboxed tools read, and the TypeScript types the
web apps use. Written by hand, they drift: a field added to the table but not the dictionary is never mapped; one
added to a view by mistake leaks personal data to tools. §6.3 asks for one definition and generated outputs. It also
says the model only grows within v1, so whatever generates migrations must refuse a breaking change.

## Decision
### 1. Entities are Pydantic models with CBM metadata
`dcs_cbm.entities` holds one class per entity (milestone A: `party`, `person`, `identifier`, `address`, `location`,
`membership`; the rest of the eleven domains in P2-T2b). A class declares only business fields, each
`Annotated[<python type> | None, <constructor>(...)]`, where the constructor (`text`, `enum`, `boolean`, `integer`,
`decimal`, `date`, `timestamp`, `country`, `currency`, `ref`, `money`, `secret`) carries the description, synonyms
for mapping (English, Hinglish, regional), PII class (`none`, `pii`, `sensitive_pii`), whether tools commonly need it
(the DRP reports its completeness), whether a row without it is quarantined, and the semantic type profiling should
detect. Enum values come from the `Literal[...]` annotation, so Pydantic and the database check agree.

`dcs_cbm.model.build` checks every entity when the module is imported and lists every problem at once: names (lower
snake case, short enough for constraint and index names), annotations matching the field type, refs to entities that
exist, money fields named `*_minor` with a `currency` field beside them, sensitive data only in `secret` fields, no
clashes with common or derived column names.

### 2. What a table looks like
- Columns: `id`, the business columns in declaration order, then the §6.3 common columns (`source_refs`,
  `attributes`, `src_created_at`, `src_updated_at`, `valid_from`/`valid_to`/`is_current` on dimensions,
  `ingested_at`, `tps_version`, `batch_id`, `dq_score`, `is_deleted`). Lineage columns are `NOT NULL`: every row is
  written by a transform from a batch.
- Dimensions (things that change: all six so far) keep SCD-2 history in the same table: primary key
  `(id, valid_from)` and a partial unique index on `id WHERE is_current`, which is also the loader's upsert target.
  Facts (P2-T2b) have primary key `id`.
- Money: a field `fee_minor` (bigint, minor units) gets a derived `fee_base_minor`; the entity's `currency` gets a
  derived `fx_rate_to_base`. Both stay empty until a rate is known (D12).
- Secrets (§8.6: PAN, Aadhaar-like numbers, bank accounts): a field `secret_value` is stored as `secret_value_enc`
  (bytea, encrypted with the tenant key), `secret_value_hmac` (keyed hash, to match without decrypting) and
  `secret_value_hint` (last characters, for display; personal data). The API and TS types never carry the first two.
- Refs are `uuid` columns with an index and no foreign key: rows of different entities load in any order, and entity
  resolution (P7) merges IDs.
- Enum, country, currency, `dq_score` and jsonb shape are `CHECK` constraints named `<table>_<column>_check`.
  Business columns are nullable; "required" is a loader rule (quarantine), so adding one later is not a breaking
  change.

### 3. Quarantine and views
- `core_quarantine.<entity>` (one per entity, as §11.2 says): lineage (`source_id`, `stream`, `source_pk`,
  `dataset_id`, `batch_id`, Bronze `locator`, `tps_version`, `mapping_spec_id`), `field_values` (the target fields as
  read, as text) and `reasons` (a non-empty array of `{code, field, ...}`), plus release time and person. Typed mirror
  columns could not hold the values that failed to cast, so the values are jsonb. Secret fields are never written
  here; the locator points at the original row in Bronze.
- `engine_api_v1.<entity>`: `id`, `src_created_at`, `src_updated_at`, `dq_score`, then every business column whose
  PII class is `none`, from the current, undeleted rows (`WHERE is_current AND NOT is_deleted` on dimensions). No
  `source_refs` (source keys can be phone numbers), no `attributes` (unmapped columns of unknown content). The views
  read `core` with their owner's rights, so `_engine_ro` reads them without any right on `core`. A column the owner
  approves for a tool later (§8.6) is a separate, per-tool view, not a change to these.

### 4. The generator and its lock
`python -m dcs_cbm.codegen` produces:
- the tenant migration, with `--migration <slug>`: it compares the model with `generated/schema.lock.json` (the state
  the existing migrations create) and writes the next Alembic revision as literal SQL: `CREATE TABLE`, `CREATE INDEX`
  and `CREATE OR REPLACE VIEW` for a new entity; `ALTER TABLE ... ADD COLUMN` for a new field; a replaced `CHECK` for
  enum values added; the reverse for `downgrade`. It then updates the lock. Migrations are files in review like any
  other, never regenerated: a tenant created next year runs the same 0004, 0005 ... as one created today.
- the field dictionary (`generated/field_dictionary.json`, ADR-0042) and the TS types
  (`packages/ts/cbm/src/generated/cbm.ts`, package `@dcs/cbm`): row interfaces per entity and a metadata map for the
  UI.

Only additive changes are generated. A removed or renamed entity or field, a changed type, nullability or default, an
enum that loses values, a view column that becomes personal data, or a change to the quarantine layout is refused
with the reasons and "breaking changes need core_v2 and an ADR (SPEC §6.3)". View columns keep their locked order and
new ones are appended, because Postgres only lets `CREATE OR REPLACE VIEW` add columns at the end.

`--check` (CI's python-quality job, the fast gate and a unit test) fails when the lock, the dictionary or the TS file
differs from what the models produce. `make codegen` rewrites the dictionary and TS file.

### 5. Tenant schema versions
`dcs_cbm.migrate.SCHEMA_VERSIONS` maps each revision to the version recorded in `tenant_db.cbm_version`, and
`CBM_VERSION` is the newest one ("0.3" for 0004). A unit test fails when the newest migration has no entry, so the
control worker (ADR-0018) never misses a rollout. It becomes "1.0" when the CBM v1 entities are complete.

## Consequences
- Adding a field is: add it at the end of its class, run `--migration`, review the SQL, add the version line.
- Every derived artefact can be checked in CI without a database; the integration test checks that Postgres, after
  the migrations, has exactly the columns, types and view columns the lock records.
- The loader (P2-T9b) writes `id` as a deterministic UUIDv5 (an ADR of its own, D7); nothing here assumes v7.
- `dcs_cbm` now depends on Pydantic and `dcs_contracts`.

## Alternatives considered
- **Hand-written SQL, dictionary and types**: what §6.3 forbids, for the drift described above.
- **SQLAlchemy models with Alembic autogenerate**: autogenerate does not know views, would also propose destructive
  changes, and needs a live database to diff against. The lock gives the same diff offline, and only the additive half.
- **Regenerating one migration that always creates the whole model**: existing tenants need `ALTER`s, not a fresh
  `CREATE`; migrations must be immutable once released.
- **History tables beside current tables** (`core.party_history`): two tables per dimension and two code paths for
  reads; §6.3 lists `valid_from`, `valid_to`, `is_current` as columns of the table itself.
- **One quarantine table for all entities**: simpler, but §11.2 asks for one per entity, and per-entity tables let
  later grants and retention differ by entity.
