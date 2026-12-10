# ADR-0066: Rule proposals: timestamps, subtotal rows and children the rows cannot fill
- Status: Accepted (P2-T6b1). Extends ADR-0049 (mapping proposals) and ADR-0059 (classification)
- Date: 2026-12-10
- Spec references: §6.4 (field proposals, row-level rules); Phase 2 plan P2-T6b; ADR-0052 (profiles), ADR-0061
  (calibration), ADR-0062 (dry runs), ADR-0064 (`parse_datetime`, the regex subset)

## Context
Until this task the rule draft left three things to a person:
- **Timestamps.** A timestamp field, such as a payment's `paid_at` or a booking's `starts_at`, had no rule, because
  `parse_datetime` only came with ADR-0064. A date or date-and-time column that named one counted for the entity's
  score, but no field read it. Orders, payments and bookings require their timestamp, so those sheets always failed
  the contract check.
- **Subtotal rows.** SPEC §6.4 asks for a filter that drops them. The dry run finds a grand total at the table's
  ends (ADR-0062), but not subtotals per group.
- **Children.** A child the classifier found but could not fill (a required field with no column) made the whole
  spec fail, so the target did not load either.

P2-T6b is split in two. P2-T6b1 (this ADR) covers these three. P2-T6b2 proposes unpivots for wide period columns
(Mapping Spec v2, ADR-0065).

## Decision
### 1. Timestamps
- **How a column fits a timestamp field:**

  | Column | Fit |
  |---|---|
  | date and time, in a format `parse_datetime` reads (the profile's `ISO 8601` or a fixed one) | 1.0 |
  | the same, but day and month could be either way round | 0.7 |
  | a date (`DATE_ONLY`): the time of day is not known, so the rule reads it as midnight | 0.8 |
  | epoch seconds or milliseconds, a time alone, text | none: no function reads them yet |

- These are ordinary matches now. The classifier's evidence-only weight (0.8 for any date or date-and-time column,
  read by no field) is gone.
- **The rule** is `parse_datetime(col, "<format>", "<zone>")`. The zone is the organisation's country's, when the
  country keeps one time among the DSL's zones: India, the UAE, Singapore, the UK, Ireland, Germany, France, Italy
  and the Netherlands.
- **A country with several zones** (the United States, Canada, Brazil, Australia, Indonesia, Spain) gets no zone.
  Times without an offset are then read as UTC, the field's confidence is at most 0.6 (`NO_ZONE`), and a note asks
  the reviewer to check.

### 2. Subtotal rows
- **When:** a text column's most frequent values (the profile's top values, ADR-0052) include a cell that is only a
  total's label.
- **The filter:** `regex_match(col, "(?i)^\s*(grand\s*total|sub\s*-?\s*total|total)\s*:?\s*$")`. It matches
  `Total`, `Sub-Total:` and `Grand Total`, but not `Total Gym` or `Net total`: only a whole cell counts, so a product
  or a party whose name starts with "Total" stays.
- **What it finds:** a subtotal repeated per group is frequent, so it shows among the top values. A single grand
  total may not; the dry run's totals check finds that one at the table's ends (ADR-0062).
- **No values:** the filter holds the pattern only, never a cell value. The worker reads the values in Python; a
  test checks that Python and DuckDB read the same labels alike.
- **The model:** its answer has no row filters (`map_fields@v3`), so a proposal from the model keeps the draft's.
- At most 20 filters, the contract's limit.

### 3. Children the rows cannot fill
A child the classifier finds (ADR-0059) is created only when the draft fills each of its required fields. Otherwise
it is left out with a note, its columns stay in `attributes`, and the target loads.

### 4. The benchmark
The new fits move a few corpus shapes between the calibration's bins, so `calibration.json` is refitted (ADR-0061).
The mapping step's results are unchanged: 54 of the 68 labelled targets are right, 1 is accepted without review, and
no wrong target is.

## Consequences
- Sheets with a required timestamp can pass the contract check and the dry run without a person.
- In a country with several time zones, every timestamp goes to review.
- A grand total that does not show among the top values still fails the totals check. A person then adds the filter
  in the Mapping Workbench (P2-T13b).
- The model sees neither the new functions nor the filters until `map_fields@v4`, whose recorded run is billed
  (P2-Q6).

## Alternatives considered
- **Filter any cell that starts with "total".** Rejected: a product or a party can be called that.
- **Find subtotal rows by their sums**, as the dry run finds a grand total. Rejected for the proposer: it needs the
  rows, and the mapping worker reads profiles only (ADR-0062 §5).
- **Read times in UTC everywhere.** Rejected: a time of day in India would be five and a half hours off.
- **Keep timestamps as evidence only.** Rejected: required timestamps made every order, payment and booking sheet
  fail.
