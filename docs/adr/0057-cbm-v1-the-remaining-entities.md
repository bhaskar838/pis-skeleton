# ADR-0057: CBM v1, the remaining entities
- Status: Accepted (P2-T2b1)
- Date: 2026-12-09
- Spec references: §6.3 (the eleven domains and their key fields, CBM governance), §8.6 (pseudonymous employees,
  secret identifiers, message bodies opt-in), plan D1 and D12, P2-Q1 (FX), P2-Q2 (the field lists);
  ADR-0041 (the CBM as code), ADR-0042 (the field dictionary), ADR-0046 (the loader)

## Context
Milestone A built six entities (party, person, identifier, address, location, membership). §6.3 names about seventy
tables in eleven domains, with key fields for a few of them. P2-Q2 asks for full v1 field lists, reviewed by the
founder before milestone B ends; after Phase 3 the engine team depends on them and every later change must be
additive. Classification (P2-T4) is calibrated on the corpus, and most corpus tables (orders, invoices, payments,
ad reports, check-ins) have no entity to land in until these exist, so they come before it.

## Decision
### 1. Sixty-five new entities, all of §6.3 but one
| Domain | New entities |
|---|---|
| Party | `party_person_role`; `party` gains `owner_employee_id` (a §6.3 key field) |
| Sales/CRM | `lead`, `pipeline`, `pipeline_stage`, `opportunity`, `opportunity_stage_history`, `activity`, `quote` |
| Commerce | `product`, `product_variant`, `price_list`, `order`, `order_line`, `return`, `cart`, `subscription`, `subscription_event` |
| Finance | `ledger_account`, `invoice`, `invoice_line`, `credit_note`, `settlement`, `payment`, `refund`, `bill`, `bill_line`, `expense`, `journal_entry`, `journal_line`, `tax_line`, `bank_transaction` |
| Marketing | `ad_account`, `campaign`, `ad_group`, `ad`, `ad_performance_daily`, `audience_segment`, `email_campaign`, `email_event`, `marketing_touch` |
| Web/Product | `web_traffic_daily`, `web_session`, `product_event` |
| Support | `ticket`, `ticket_event`, `csat_response` |
| People/HR | `department`, `role`, `employee`, `employment_event`, `attendance_daily`, `payroll_run`, `payroll_line` |
| Operations | `inventory_item`, `stock_level_daily`, `stock_movement`, `purchase_order`, `purchase_order_line`, `shipment`, `booking` |
| Communication | `conversation`, `message` |
| Generic | `custom_entity_def`, `custom_entity_row`, `document` |

Every §6.3 key field is there, under the conventions of ADR-0041 (money in `*_minor` with the entity's `currency`,
refs ending in `_id`, enums lower snake case with an `other`). The field lists are in the entity modules and the
field dictionary; M-07 will show them (P2-T13d).

### 2. Dimension or fact
- **Dimensions** keep SCD-2 history: things whose state is worth tracking over time (party, product, employee,
  opportunity, ticket, subscription, campaign ...).
- **Facts** are one row per event or document: orders, invoices, payments, lines, daily metrics, events, movements.
  A document's status still changes (an order is shipped, an invoice paid); the fact loader (P2-T2b2) updates the
  row in place, keyed by its source record, without history.

### 3. Choices the SPEC leaves open
- **`fx_rate` is not an entity yet.** It needs two currencies per row, and its source is P2-Q1. Until then
  `amount_base_minor` follows D12. An expense keeps the rate its source used (`exchange_rate`), as written there.
- **Employees are pseudonymous (§8.6).** The entity carries `employee_code` and `full_name` as personal data, but the
  loader refuses `employee` until it pseudonymises names and IDs (P2-T9c). Attendance and pay rows point at an
  employee by ID only; `payroll_line` can be a department's total (the §8.6 default).
- **No bank account numbers.** They are secret identifiers (§8.6); `bank_transaction` names the account as the
  business calls it, or links its ledger account.
- **Message bodies are not a field** (§6.3: metadata; P1-Q7: body opt-in). A body column can be added later without
  breaking anything.
- **`appointment`/`booking` is one entity, `booking`**, which also holds recorded visits (a gym's check-ins): a kind
  (`appointment`, `class`, `reservation`, `visit`) tells them apart.
- **A payment pays one invoice or order** (`invoice_id`, `order_id`). Splits across invoices are rare in the corpus;
  an allocation entity can be added later.
- **`price_list` is one row per price** (list, product, price, dates); the list itself has no table.
- **`custom_entity_row` keeps its values in `attributes`**, which every core table has; it adds only the link to its
  definition and a label.
- **Names the common columns take are not reused.** A business field never repeats `src_created_at`: a lead's or a
  deal's creation time is that common column.

### 4. Semantic types
Fields name the semantic type profiling detects where one exists (`email`, `phone`, `person_name`, `org_name`, `url`,
`city`, `state`, `sku`, `invoice_no`), so classification can match a column's semantic type to a field's.

### 5. Tenant schema 0008, CBM 0.7
`dcs_cbm.codegen --migration` writes the tables, quarantine tables and `engine_api_v1` views of the new entities, and
the new `party` column (571 statements). Nothing existing changes, so the change is additive (§6.3 governance). The
field dictionary and `@dcs/cbm` are regenerated.

### 6. What the loader refuses for now
- Fact entities, until P2-T2b2 (as before, ADR-0046).
- `employee`, until P2-T9c pseudonymises names and IDs: `dcs_transform` refuses a spec that loads it, whatever its
  fields.

## Consequences
- Most corpus tables now have an entity to land in; what fits none can still load as a custom entity.
- **Classification of children** (P2-T6a1's rule) needed one change with more entities: a child is an entity that
  points at the target and reads a column that neither the target nor a better child reads. Before, a member sheet
  would have become people with memberships, subscriptions and bookings, since all three can read a plan and a fee.
- Fact entities are in the schema, the dictionary and the views, but the loader refuses them until P2-T2b2.
- The field lists are the builder's (P2-Q2): the founder's review before milestone B ends can still change anything
  here without a `core_v2`, since nothing outside the platform reads them yet.

## Alternatives considered
- **Facts with SCD-2 history too.** Every status change of an order would be a version; the engines read current
  documents, and the source's own timestamps carry the timeline.
- **One payment allocation entity now.** It would make every payment mapping two-level for a case the corpus barely
  has.
- **`fx_rate` as a mapped entity** with a text second currency: it would invite rates from any customer file into
  every conversion before P2-Q1 decides the source.
