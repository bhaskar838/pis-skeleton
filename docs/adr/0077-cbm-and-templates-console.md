# ADR-0077: The CBM and templates console (M-07)
- Status: Accepted (P2-T13d2). Builds on ADR-0041 and ADR-0057 (the CBM as code), ADR-0067 (mapping templates),
  ADR-0063 §5 (Mapping Memory)
- Date: 2026-12-11
- Spec references: §9 M-07 (CBM versions, the field dictionary, mapping templates, Mapping Memory statistics), §8.3
  (staff see tenant metadata only); Phase 2 plan P2-T13d

## Context
The CBM, its field dictionary, the tenant schema's revisions and the mapping templates are code in `dcs_cbm`: a
release carries one of each. Tenant databases record the CBM version they were migrated to (`tenant_db.cbm_version`).
Mapping Memory holds, per organisation, the fields people accepted with the header, the semantic type, a signature
and an embedding: an organisation's metadata, which staff do not read. Staff need one page that shows which model
this release carries, which tenants are behind, what each entity holds and what mapping has learned.

## Decision
- **Two read routes**, `platform:tenants:read`, in their own router (`routers/model_admin.py`); reading changes
  nothing, so they are not audited:
  - `GET /v1/admin/model`: the CBM's version, the tenant schema's version and newest revision, the dictionary's
    version, every revision with its CBM version, ready tenant databases counted by recorded CBM version, every
    entity with counts of its fields (commonly needed, required, personal, sensitive), the templates (target,
    children, roles and the required ones, the parser and stream they are limited to) and Mapping Memory's counts;
  - `GET /v1/admin/model/entities/{name}`: one entity's fields as the field dictionary describes them, then the
    fields every entity has.
- **What this release carries, not what a database says**: the routes read `dcs_cbm`'s generated dictionary,
  `SCHEMA_VERSIONS` and `TEMPLATES`. A tenant database on an older version shows as a count, which the rollout
  (`TenantMigrateWorkflow`, in waves) brings forward.
- **Mapping Memory as counts only**: remembered fields, organisations, accepted versions, the embedding models, the
  newest write, and the 30 CBM fields most organisations agree on with their counts. Never a header, a signature,
  an embedding or which organisation remembered what. The sharing threshold is shown as the mapping worker reads the
  panel (`fuel_lines.mapping_memory_shared_orgs`: 1 counts as 2, 0 is off), with the fields that reach it.
- **The page**: `apps/admin` `/model` under Fuel lines, with `/model/{entity}` for the field table; templates link
  to the entity each row fills.

## Consequences
- A template or entity added in code shows after the release that carries it; there is nothing to edit here, as a
  released template never changes (ADR-0067).
- The memory counts are one grouped scan of `mapping_memory` per page view; at P2's volumes that is small.
- Editing the CBM or templates from the console is not offered: they change only through code review, codegen and a
  migration.
