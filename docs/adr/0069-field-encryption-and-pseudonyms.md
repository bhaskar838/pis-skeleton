# ADR-0069: Secret fields encrypted per field, employees pseudonymised, and the PII vault
- Status: Accepted (P2-T9c). Builds on ADR-0045 (deterministic core IDs), ADR-0046 (the loader) and ADR-0068 (replay)
- Date: 2026-12-11
- Spec references: §8.6 (privacy: sensitive identifiers encrypted per field with the tenant DEK; employees
  pseudonymised with a keyed HMAC and a reversible map with stricter permissions), §6.3 (People/HR: employee
  pseudonymous by default); Phase 2 plan D9 and P2-T9c; ADR-0041 (`<x>_enc`, `<x>_hmac`, `<x>_hint` columns)

## Context
The CBM has had the columns for this since ADR-0041. A `secret` field `<x>` (`identifier.secret_value`: PAN,
Aadhaar-like numbers, bank accounts) is stored as `<x>_enc`, `<x>_hmac` and `<x>_hint`. The first two are not in the
`engine_api_v1` views. `employee` is pseudonymous by default. Until now the compiler refused both (ADR-0046), so no
spec could load an employee or a secret identifier.

Three facts shape the design:
- **A replay writes the same rows** (ADR-0068), and the loader only rewrites a row whose values changed. Randomised
  encryption would change every secret on every load.
- **A core ID is a hash of the source record's identity** (ADR-0045). For an employee keyed by a staff number, anyone
  who knows the tenant, source and stream could hash `E001`, `E002` and so on, and find the employee's row. A
  pseudonymised name would not help if the ID gives the code away.
- **The loader stages rows in DuckDB and copies them to Postgres.** The key must never reach Postgres, and DuckDB
  has SHA-256 but no HMAC or AES.

## Decision
### 1. Keys
`dcs_transform.protect.Keys` holds five 32-byte keys. The transform worker derives each one from the tenant's data
key with `Vault.derive` (HKDF-SHA256) for its own purpose:

| Key | Purpose |
|---|---|
| `encryption` | `core-field-encryption` |
| `nonce` | `core-field-nonce` |
| `matching` | `core-field-matching` |
| `pseudonym` | `core-pseudonym` |
| `identity` | `core-identity` |

A released purpose never changes. The keys stay in the worker process: they are not in workflow inputs or results,
and `Keys.__repr__` shows only the tenant.

### 2. Secret fields
For a `secret` field, DuckDB stages the value as read. On its way to Postgres the loader fills three columns:
- **`<x>_enc`**: AES-256-GCM. The nonce is `HMAC(nonce key, place ‖ value)` cut to 12 bytes, and the associated
  data is `tenant|entity.field` (the place). The same value in the same place therefore always gives the same bytes,
  so a replay or a second load changes nothing. A value moved to another tenant or field does not open. The layout
  is `0x01`, then the key's 8-byte fingerprint, the nonce and the ciphertext with its tag. A value sealed under an
  older data key is recognised as such.
- **`<x>_hmac`**: HMAC-SHA256 (hex) of the canonical form (no spaces or hyphens, in capitals), so equal numbers
  written differently match without decrypting.
- **`<x>_hint`**: the last four characters of the canonical form. It is empty when the form has eight characters or
  fewer, so the hint never shows most of a short value.

The deterministic nonce means equal values in one field have equal ciphertexts. That shows no more than `_hmac`
already does, which the CBM asks for so values can be matched.

### 3. Pseudonyms
For an entity in `PSEUDONYMOUS` (`employee` for now), these values are replaced by pseudonyms:
- every personal field (PII class `pii`: code, name, e-mail, phone);
- every attribute value, the explicit ones and the unread columns kept by §6.3;
- the source key, in `source_refs` and in the quarantine.

A pseudonym is `p_` and 26 base32 characters (130 bits) of `HMAC(pseudonym key, place ␀ value)`. It is the same for
the same value in the same field across loads and datasets of the tenant, and says nothing outside it. Enums, codes,
dates and references stay as they are. A quarantined employee row shows no values, only its reasons.

### 4. Keyed IDs
The entities of one spec share its source key. When the spec creates a pseudonymous entity, or its source key reads
a column that a secret field reads, every entity of the spec gets two things:
- **A keyed ID.** Its ID is made from `keyed_pk = SHA-256(identity key (hex) ␟ source key)` instead of the source key
  (`ids.keyed_pk`, pinned by a golden test like the ID itself). So are its `ref` values.
- **A pseudonymised source key.**

The query computes the keyed key in DuckDB with SHA-256. The identity key is its last parameter, added by
`EntityPlan.arguments` and never held by `mapping_spec.compiled`. Length extension does not matter here: the hash
names a row, it does not authenticate anything.

### 5. The PII vault
Tenant schema 0011 (CBM 0.10) adds `core.pii_vault`:
- **Columns:** `pseudonym` (primary key, checked against the form), `entity`, `field`, `sealed` (the value encrypted
  as in §2 for its place) and `created_at`.
- **Privileges:** the worker role has `INSERT` only. The loader adds each load's pseudonyms with
  `ON CONFLICT DO NOTHING`, which needs nothing more. No tenant role can read, change or delete a row.
- **Reading:** re-identifying someone (data-subject requests, §8.7) is a later, audited path through the owner role.
- **Reach:** the data-api's core routes take their tables from the CBM, which does not name this one.

Rows are never deleted by a load or a replay. A value that leaves core keeps its vault row until erasure (§8.7)
exists.

### 6. Where it runs
The loader protects rows between `fetchmany` and the binary `COPY`, in Python, for plans that protect something.
Other plans copy DuckDB's rows unchanged. Employee and identifier sheets are small next to facts, so the per-row cost
lands where the volume is low. The dry run binds the same identity key, and its Workbench preview shows what core
would hold: the hint or the pseudonym.

### 7. What is still refused
A field or attribute that reads a column a secret field reads is refused at compile time, because it would store the
value in clear. A source key that reads it is protected instead (§4).

## Consequences
- **Employees and secret identifiers load.** The proposer maps employees as it maps any entity. It still leaves a
  secret field to a person: the classifier gives secret fields no type fit, and changing that would move the mapping
  benchmark's calibration (ADR-0061).
- **A data-key rotation changes every pseudonym, keyed ID and ciphertext.** Rotating a tenant's data key needs a
  replay (ADR-0068) to protect core again. Vault rows sealed under the old key stay recognisable by their
  fingerprint. Rotation is not built yet.
- **Matching across sources works on pseudonyms.** The same employee code from two sources has the same pseudonym
  in `employee_code`. The keyed IDs still differ by source, as unkeyed IDs do.
- **Attributes of an employee are opaque.** A column kept in `attributes` is a pseudonym, even when it holds
  something harmless like a shift name. A tool that needs it needs a mapped field, or a reviewed exception later.
- **The vault grows with distinct values.** Each distinct value of each protected field gets one row per data key.
- **The worker sees clear values in memory**, as it always did while staging. They never reach a log, a workflow or
  the tenant DB in clear.

## Alternatives considered
- **Encrypting in Postgres (`pgcrypto`).** Rejected: the key would travel in SQL to the database, and `pgcrypto` is
  an extension the tenant DBs do not have.
- **Randomised nonces.** Rejected: every load would rewrite every secret, and a replay would not be byte-identical.
- **Dropping the unread columns of an employee instead of pseudonymising them.** Rejected: §6.3 keeps every source
  value, and the vault can give them back.
- **Keeping explicit attributes in clear.** Rejected: one rule for every text value of an employee is easier to
  check than trusting each spec.
- **Pseudonyms computed in DuckDB with SHA-256.** Rejected for the values: the vault needs encryption anyway, which
  means Python. Kept for IDs, where DuckDB must compute the hash because child rows refer to it.
- **A separate schema for the vault.** Rejected: plan D9 names `core.pii_vault`. Table privileges are what keep it
  apart.
