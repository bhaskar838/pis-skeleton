# ADR-0045: Deterministic core IDs (UUIDv8 over SHA-256)
- Status: Accepted (P2-T9b1)
- Date: 2026-12-08
- Spec references: §6.3 (common columns: "`id` uuid (v7), DCS golden ID"), §13 P2 (a replay gives byte-identical
  rows); Phase 2 plan D7 (deterministic core IDs, "a UUIDv5 over (tenant, entity, source, stream, source primary
  key)"); RFC 9562 §5.8 (UUID version 8) and Appendix B.2 (a name-based version 8 UUID with SHA-256)

## Context
SPEC §6.3 gives every core row a time-based UUIDv7. A replay of the same Bronze would then write new IDs, and the
Phase 2 determinism test (byte-identical rows on replay) could not pass. Plan D7 replaces it with a name-based UUID
over the source record's identity, so the same record always gets the same ID. D7 names version 5.

The ID is computed where the rows are staged. The loader (ADR-0046) stages in DuckDB, and the Transform DSL compiles
to both DuckDB and Postgres (ADR-0043), so either engine may need to compute an ID: a Postgres-side load path, a
lookup by source key, or a repair script. Version 5 is SHA-1. DuckDB has SHA-1, but Postgres has it only through
`pgcrypto`, which tenant databases do not install. Both engines have SHA-256 built in.

## Decision
- A core row's `id` is a version 8 UUID (RFC 9562 §5.8, laid out as in its Appendix B.2):
  1. The name is `tenant_id ␟ entity ␟ source_id ␟ stream ␟ source_pk`, joined with U+001F (the unit separator),
     encoded as UTF-8. The first four parts are platform identifiers, which never contain it, and the key comes last,
     so a name splits back into its parts one way only.
  2. Take the first 16 bytes of its SHA-256.
  3. Set the high nibble of byte 6 to `8` (the version) and the two high bits of byte 8 to `10` (the variant).
- `entity` is the CBM table (`person`, `membership`). The same source record gets a different ID in each entity it
  creates, so a child mapping's `ref(person)` is the person ID of the same source record (ADR-0046).
- `source_pk` is the Mapping Spec's `source_pk` expression, evaluated per row. A row without a key gets no ID and goes
  to quarantine (`missing_key`).
- `dcs_transform.ids.core_id` is the reference implementation. The loader computes the same value in DuckDB
  (`hash_sql`, `uuid_sql`), and a Hypothesis test compares the two on 300 random names per run.
- The golden value is pinned in a test:
  `core_id("org_x", "person", "src", "t001_members", "M1") == 6d900bbd-7dd0-837a-9b02-625943ca3f9e`.
  Changing the formula would give every stored core row a new ID, so it needs a new ADR and a migration of the IDs.
- `ingested_at` and `batch_id` are not part of the name, as D7 says.

## Consequences
- This ADR supersedes SPEC §6.3's "uuid (v7)" for core rows, and D7's version 5. The SPEC text stays as written, as
  with earlier ADRs. Other tables keep their IDs.
- A replay of the same batch writes the same IDs. With `valid_from` taken from the batch (ADR-0046), it writes the
  same rows.
- If a source changes a record's key, the record gets a new ID: to the platform it is a new record. Entity
  resolution (Phase 7) links the two by their values and picks a survivor, as it already does across sources.
- IDs do not reveal time order. Nothing orders core rows by ID; ordering uses `valid_from` and `ingested_at`.
- The ID depends on the tenant ID, so the same source record in two tenants has two unrelated IDs. A leaked ID says
  nothing about another tenant's rows.
- 122 bits of SHA-256: even at a billion records in one entity of one tenant, the chance of two sharing an ID is
  about 10⁻¹⁹. Nothing guards against it beyond that.

## Alternatives considered
- **UUIDv5 (the plan's D7)**: SHA-1. It needs `pgcrypto` in every tenant database to compute the same ID in Postgres.
  Version 8 is the RFC's layout for a name-based UUID with another hash.
- **UUIDv3 (MD5, which Postgres has built in)**: MD5 is a weaker hash. Version 8 costs nothing more in either engine.
- **UUIDv7 (the SPEC) plus a separate stable key**: every load would look up existing IDs by key before writing, and
  a replay would still give new IDs to rows it inserts. The determinism test needs stable IDs.
