# ADR-0058: Loading facts, and amounts in the base currency
- Status: Accepted (P2-T2b2)
- Date: 2026-12-09
- Spec references: §6.3 (common columns, SCD-2 for dimension entities, money as minor units with a base amount),
  §8.2 (least privilege); Phase 2 plan D9 (loading) and D12 (money); ADR-0046 (the compiler and loader), ADR-0047
  (the transform worker and its Control DB role), ADR-0057 (the CBM v1 entities)

## Context
ADR-0057 made the CBM v1 complete: 71 entities, 39 of them facts (an invoice, a payment, a day's ad spend). Until
now the compiler refused every fact (ADR-0046 §1), because the loader only knew how to keep dimension versions.

Two things remained of plan D9 and D12:
- How a fact row changes when its record changes. A fact table has no `valid_from`, `valid_to` or `is_current`:
  §6.3 keeps SCD-2 versions for dimensions only.
- The base amounts. Every money field `<x>_minor` has a `<x>_base_minor` column, and the row an
  `fx_rate_to_base`. D12 fills them only where no rate is needed, the amount being in the organisation's base
  currency. Rates for other currencies wait for a rate source (P2-Q1). The base currency is the business profile's
  (O-01), which lives in the Control DB, which the transform worker's role could not read (ADR-0047 §2).

## Decision
### 1. Compiling
- The fact refusal is gone: a spec may write any CBM entity, target or child.
- Still refused at compile time:
  - `employee`, until names and IDs are pseudonymised (P2-T9c, §8.6);
  - `secret` fields (field encryption).

### 2. Writing a fact
One row per source record, keyed by its core ID (ADR-0045). For each stage row without reasons:
| The row with its `id` | What happens |
|---|---|
| none | inserted |
| written from a batch extracted no later than this one, and different | updated in place: the mapped fields, `attributes`, `tps_version`, `batch_id`, `ingested_at` |
| written from a newer batch (by `extracted_at`) | nothing: an older export loaded late changes nothing |
| equal in every mapped field, `attributes` and the base amounts | nothing |
- "Different" is the same comparison as for dimensions (ADR-0046 §4), plus the base amounts of §3.
- A batch with the same `extracted_at` updates the row, so a corrected spec reloads its batch, as for dimensions.
- `source_refs` is written on insert and kept: the record is the same one.
- Counts: an update in place counts as `corrected`. `versioned` is always 0 for a fact. The audit event and the
  realtime event (both `core.dataset_loaded`) keep their shape.
- Quarantine is the same as for dimensions.

### 3. Base amounts (D12)
- For any entity, dimension or fact, whose spec maps `currency` and at least one money field:
  - when the row's `currency` is the organisation's base currency, `fx_rate_to_base` is 1 and each mapped
    `<x>_base_minor` is a copy of `<x>_minor`;
  - otherwise both stay empty.
- Nothing is converted, so no rate and no rounding are involved, and no figure is invented.
- The base amounts are part of "different". A base currency set after a load reaches the rows at their next load:
  - a reload of the same batch corrects them;
  - a newer batch versions a dimension and updates a fact.
- The worker reads the base currency once per load. A value that is not three capital letters counts as none, and
  then no base amounts are written.

### 4. The transform role reads the base currency
- Control migration 0010 grants `dcs_control_transform`:
  - `SELECT (id, business_profile)` on `org`;
  - `SELECT (org_id, user_id, status)` on `membership`, the columns `org`'s row policy reads (its `EXISTS` runs as
    the reader).
- It still writes nothing. It still cannot read an org's name, region or tenant, a member's role, `tenant_db` or
  `platform_secret`.
- The worker reads in the org scope of the load it runs (`org_tx(org_id, None)`). The org's own row policy then shows
  one organisation, so even a query without a filter sees only that one.
- `tests/isolation/test_transform_role.py` checks these grants: other columns and every write are refused, and
  without a scope the role sees no org.

## Consequences
- 32 of the 39 facts can load now. Seven have a required timestamp: `order.ordered_at`, `payment.paid_at`,
  `web_session.started_at`, `product_event.occurred_at`, `stock_movement.moved_at`, `booking.starts_at` and
  `message.sent_at`. The DSL has no function that makes a timestamp yet, so every such row would be quarantined
  `required:<field>`. They load once `parse_datetime` arrives (P2-T5b).
- A required reference is filled by `ref(entity)`, which names the row the same source row creates in the same spec
  (ADR-0046 §2). So in practice `order_line` waits for `order`, and `employment_event` and `attendance_daily` wait
  for `employee` (P2-T9c).
- A fact keeps only its latest state. An invoice that went from issued to paid shows paid. The earlier state is
  still in Bronze, in the batch that carried it. Fact history (for example, status changes over time) is not part
  of Phase 2.
- Changing the base currency changes the base amounts of a dataset only when it next loads. Until every dataset has
  reloaded, rows can hold base amounts for the old base currency. Reloading after such a change is left to the
  person who made it.
- Amounts in other currencies have no base amount. Reports that sum base amounts leave them out until P2-Q1 has a
  rate source.

## Alternatives considered
- **SCD-2 for facts too**: §6.3 keeps versions for dimensions only, and a fact table has no version columns. A fact's
  history is its source batches.
- **Insert a new row for every load of a record**: the same invoice would be counted once per export.
- **The latest load always wins**: an old export loaded late would undo a newer one, as it would for dimensions
  without the `valid_from` rule.
- **The base currency passed in by the workflow's caller**: the mapping workflow and the workbench would both have
  to read it, and the activity would trust its input for a value that changes amounts. Reading it in the activity
  keeps it in one place, under the role's grants.
- **Convert other currencies with a fixed or daily rate now**: no rate source has been chosen (P2-Q1), and a figure
  computed from an unsourced rate is worse than an empty one.
