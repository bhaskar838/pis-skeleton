# ADR-0070: The Data Readiness Profile v1 and its snapshots
- Status: Accepted (P2-T12). Builds on ADR-0046 (the loader), ADR-0058 (base amounts) and ADR-0068 (TPS and replay)
- Date: 2026-12-11
- Spec references: §6.11 (the DRP: the Floor 2 → Floor 3 handshake), §17.3 (DRP v1, abridged), §10 (`GET /v1/drp`),
  §11 (`drp.snapshot`), §0 rule 3 (contracts are law); Phase 2 plan P2-T12

## Context
The Assignment Engine (Phase 3) reads nothing about a tenant's data except the DRP and the Business Profile. Tools
state their requirements as paths into it (`entities.invoice.history.months >= 1`, §17.4). So the DRP has to be a
contract other teams can write against: strict, versioned, and the same for the same data.

§17.3 is an abridged example, not a schema. It leaves open:
- which date an entity's history is measured on;
- which fields "tools commonly require";
- what READY, PARTIAL and MISSING mean;
- when a new document is worth keeping.

Two facts shape the answers:
- **The CBM already marks commonly needed fields.** Each field has a `needed` flag (ADR-0041), and the Field
  Dictionary publishes it.
- **Loads and replays repeat.** A load that changes nothing (ADR-0046) and a replay of the same TPS version
  (ADR-0068) write the same core. Storing a new DRP each time would fill `drp.snapshot` with copies.

## Decision
### 1. The contract
`contracts/drp.v1.json` (`urn:dcs-pis:contract:drp:v1`) is strict, like every contract here. `dcs_contracts.drp`
validates against it (`validate_drp`, `drp_errors`). §17.3's shape is kept, with these additions:

- `entities` lists **every entity of the CBM version**, present or not. A tool asking about an entity the tenant
  never loaded reads `present: false`, not a missing path.
- `history` names its `field`. It is `null` when the entity has no date to measure, or no row has one.
- `base_amounts`: for entities with amounts, the share of rows with a base amount (ADR-0058). A tool that sums across
  currencies needs it.
- `dq_score` is `null` until data quality rules exist. It is the mean of the rows' `dq_score`, which nothing fills
  yet.
- `parties` is present only for entities with a `party_id`, and for `party` itself (its row count).

### 2. What each entity says
`dcs_transform.drp.build` reads core. A dimension's rows are its current versions; a fact's rows are its records.
Deleted rows never count.

| Key | Rule |
|---|---|
| `rows` | Rows. None: `{"present": false}` |
| `parties` | Distinct `party_id` |
| `history` | The span of the entity's first required date or timestamp field, else its first needed one, as UTC dates. `months` counts calendar months from first to last, both included; `gap_months` counts the months in that span with no row |
| `completeness` | For each `needed` field, the share of rows with a value. A secret field counts its `_hmac` column (ADR-0069) |
| `freshness_hours` | Hours since the newest batch behind the rows was extracted |
| `sources` | The source IDs in the rows' `source_refs` |

### 3. Domains and business signals
These rules are part of DRP v1. They are constants in code, not panel settings. A tool's requirement must mean the
same thing in every deployment, so a different rule is a new DRP version.

- **Domains.** A domain is MISSING when none of its entities has rows. It is READY when it has a fact with rows (or
  has no facts, like `party`), and every entity with rows has, on average, at least 0.8 of its needed fields filled.
  Otherwise it is PARTIAL.
- **`revenue_model`.** `subscription` (membership or subscription rows), `transactional` (orders, invoices or
  payments), `project` (quotes).
- **`b2c_ratio`.** The share of typed current parties that are `b2c`. It is `null` when no party has a type.
- **`locations`.** The count of current locations.
- **`currencies`.** The ISO codes found in any entity's `currency`.
- **`channels`.** The ten most common order channels, lower-cased.

### 4. Snapshots
Tenant migration 0012 (CBM 0.11) adds `drp.snapshot`: `generated_at`, `drp_version`, `tps_version`, `cbm_version`,
`content_hash` and the document as `jsonb`. The `rw` role may add and read rows; it may not update, delete or
truncate them. History stays for the Assignment Engine's re-assessments to compare.

`drp.snapshot()` does the following:
1. It builds the document in one repeatable-read, read-only transaction.
2. It validates the document against the contract.
3. It takes an advisory lock and keeps the document only when its `content_hash` differs from the latest snapshot's.
   The hash leaves out `generated_at` and each `freshness_hours`, which change with the clock.

The transform worker takes a snapshot after each load and each replay. It runs after the load's transaction commits,
so a slow or failing DRP never rolls a load back. When a snapshot is written, the worker publishes `drp.updated`. A
contract failure is logged with its errors (paths and rules, no values) and the load still succeeds. A load that
changes nothing writes no snapshot and sends no event.

### 5. The route
`GET /v1/drp` (data-api) returns the latest snapshot: `generated_at`, `content_hash` and the document. Before the first
load it returns 404 `no-drp`. It needs `studio:read`, and it reads the tenant's own database as `<tenant>_ro` through
`TenantContext`.

## Consequences
- The DRP holds counts, shares, dates, codes and source IDs. No personal value leaves core this way, pseudonymised
  employees included. Channel names are cut to 64 characters.
- Each `build` runs about three queries per CBM entity (71 today), plus one per present entity with a currency, all
  scans of core. That is cheap at Phase 2 sizes. A tenant with very large facts may need the snapshot moved to its
  own activity, or indexes for it; that is a Phase 7 measurement.
- `dq_score` stays `null` until data quality rules exist. Tools should not require it yet.
- The spec's `drp.snapshot (version, body jsonb, created_at)` is built with explicit version columns and a content
  hash instead of one `version`. The Assignment Engine can find the snapshot a recommendation used by its ID.

## Alternatives considered
- **A new snapshot after every load.** Simple, but it buries real changes among identical copies.
- **Readiness thresholds as panel settings.** Rejected: a tool's requirement would mean different things in different
  deployments.
- **Building the DRP inside the load transaction.** Rejected: it would hold the load's locks longer, and a DRP bug
  would fail loads.
