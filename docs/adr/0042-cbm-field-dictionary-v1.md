# ADR-0042: CBM Field Dictionary v1
- Status: Accepted (P2-T2a)
- Date: 2026-12-08
- Spec references: §0 rule 3 ("contracts are law"), §6.3 ("(b) the JSON field dictionary for mapping"), §6.4
  (classification by rules, embeddings and the LLM; field proposals; the DSL "type-checked against the CBM field
  type"), §8.6 (PII classes), §17.3 (the DRP reports completeness of commonly needed fields); Phase 2 plan D1, D10;
  ADR-0017 (how contracts live), ADR-0041 (the CBM as code)

## Context
Mapping needs a machine-readable list of what it can map to: entities and fields, their types, the words sources use
for them, and which ones carry personal data. The mapping worker, the DSL type checker, the Workbench (D-03) and the
DRP all read it, and Floor 3 teams will too. It is generated from the models (ADR-0041), but its shape is a contract
between those readers and the generator, so it gets a schema and a version like the manifest.

## Decision
- `contracts/cbm_field_dictionary.v1.json` (JSON Schema 2020-12, `$id`
  `urn:dcs-pis:contract:cbm_field_dictionary:v1`, strict) defines the document; `dcs_contracts.cbm_field_dictionary`
  validates against the shipped copy and adds what the schema cannot say: entity names unique, field names unique
  within an entity (common fields included), refs pointing at entities that exist. Errors name the JSON path and
  the rule.
- The document: `dictionary_version` "1.0", `cbm_version` (the CBM major line, "1.0"), `schema_revision` (the tenant
  migration that creates these tables), `common_fields` (the common columns a Mapping Spec may write:
  `src_created_at`, `src_updated_at`, `is_deleted`) and `entities`. An entity has `name` (its table), `label`,
  `domain` (one of §6.3's eleven), `kind` (`dimension` or `fact`), `description`, `synonyms` and `fields`. A field has
  `name` (the target in a Mapping Spec), `type`, `description`, `synonyms`, `pii`, `needed`, `required`, optionally
  `semantic`, `values` (exactly for enums), `ref` (exactly for refs), `precision`/`scale`, and `columns`: the stored
  columns it fills (`fee_minor` → `fee_minor`, `fee_base_minor`; `secret_value` → `_enc`, `_hmac`, `_hint`).
- Rules the schema enforces: a `secret` is `sensitive_pii` and only a `secret` may be; synonyms are trimmed and
  unique; names are lower snake case.
- `dcs_cbm.codegen` validates the dictionary before writing it to `dcs_cbm/generated/field_dictionary.json`; the
  package ships the file, so workers read it without the repository.
- Within v1 the dictionary only grows (new entities, fields, synonyms, enum values), as the CBM does. Semantic types
  are a pattern, not a closed list, so a new detector (P2-T1b) needs no contract change.

## Consequences
- Readers can rely on the shape without importing `dcs_cbm`; a TS reader gets the same facts from `@dcs/cbm`.
- A new field type or field attribute is a contract change (v2 and an ADR), as for the manifest.

## Alternatives considered
- **No schema, the generator's output is the contract**: readers outside Python would have nothing to validate
  against, and a generator bug would reach them unnoticed.
- **Closed list of semantic types in the schema**: every new profiling detector would need a new contract version.
