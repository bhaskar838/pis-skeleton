# ADR-0052: Full profiling: statistics, amounts and other readings
- Status: Accepted (P2-T1a)
- Date: 2026-12-08
- Spec references: §6.2 (column stats, type inference), §6.4 (`parse_amount`, `excel_serial_to_date`), §8.6
  (masking before any prompt); plan D6 (no cell value in a prompt before masking), D8 (Bronze keeps values as
  received); ADR-0021 (basic profiles, the DuckDB sandbox), ADR-0043 (the Transform DSL), ADR-0044 (released helpers
  never change), ADR-0049 (the rule draft)

## Context
ADR-0021's basic profile gives each column a type, its blanks, a distinct estimate and its range. §6.2 asks for more:
mean and deviation of numbers, length statistics, the 20 most frequent values, a histogram, and types the basic
profile does not know: currency amounts (₹ $ € £, lakh and crore grouping), Excel serials, Unix times and JSON. The
mapping (ADR-0049) reads an amount with the DSL's `parse_amount`, so the profile and a load must agree on what an
amount is.

## Decision
### 1. Same place, same sandbox, two passes
- The profile still runs on the control worker over local copies of the Bronze parts, in the locked DuckDB of ADR-0021.
  The DSL's macros (`dcs_dsl.install`) are created in it before the lock.
- **Pass 1** is the basic profile's query, extended: the checks, counts, lengths, range, moments, and
  `approx_top_k` to pick the 20 most frequent values.
- **Pass 2** reads the rows again: it counts those 20 values exactly, draws the histogram from the range pass 1
  found, and reads an amount column's currency.
- Values never appear in SQL text. Pass 2 binds the top values as a list parameter.
- `profiler_version` becomes `full-1`. Existing profiles keep `basic-1`. A dataset is profiled once (ADR-0021), so
  older datasets keep their basic profile.

### 2. What a column's statistics hold
| Key | Columns | Meaning |
|---|---|---|
| `null_share` | all | missing share of the rows read (blank after trimming counts as missing) |
| `min_length`, `max_length`, `avg_length` | with values | lengths of the trimmed values |
| `candidates` | all | every check some value passes, with its share (as in ADR-0021) |
| `format`, `ambiguous` | dates, times, amounts | as in ADR-0021; amounts: `decimal_point` or `decimal_comma` |
| `min`, `max` | ordered types | the values as received, ordered by the parsed value |
| `mean`, `std` | integer, decimal, percentage, amount | ten significant digits; `std` is the sample deviation |
| `scale`, `precision` | decimal | digits after the point; digits in all |
| `top_values` | with values | `[{value, count}]`: at most 20, by count then value, counted exactly |
| `histogram` | numbers, amounts, dates, datetimes, times | `{from, to, counts}`: ten equal-width bins from the minimum to the maximum (the maximum is in the last). `from` and `to` are numbers, or ISO dates, timestamps or times of day. No histogram when every value is the same |
| `currency` | amounts | ISO 4217 code, when every symbol or code in the column names the same currency |

- Numbers in the statistics are finite floats. jsonb has no NaN or infinity, so a non-finite value is left out.
- The `dataset_profile` document says what `top_values` and `histogram` mean, as it already does for distinct
  counts.

### 3. Types: the first check every value passes
The order of ADR-0021 holds, with two new types after the times:
1. **`amount`**: exactly what `parse_amount` reads (with the decimal point first, then the decimal comma). That
   means a currency symbol or code before or after the number, signs, `(500)`, `Cr`/`Dr`, `/-`, and lakh or
   thousands grouping.
   - A bare number with a leading zero stays text, as for integers.
   - Amount checks are skipped when plain integers or decimals fit the sample, because a plain number is already a
     type, and those checks are the costliest. The cost: a column whose sample holds only plain numbers and whose
     later values carry symbols ends as text, the one case where the sample decides.
2. **`json`**: an object or array that `json_valid` accepts.

**Other readings of whole numbers are candidates, never the type.**
- `excel_serial` (20000 to 79999, which is 1954 to 2118), `epoch_seconds` and `epoch_milliseconds` (2000 to 2100)
  are listed in `candidates` with their share. The column stays `integer`, because without its name nothing tells
  "45292" the date from "45292" the quantity. Ten-digit mobile numbers lie beyond 2100 as Unix times.
- The DSL cannot read these yet. `excel_serial_to_date` is §6.4 and comes with P2-T5b. The mapping can use the
  readings then.

### 4. The profile reads amounts as the DSL does, at a seventh of the cost
- `dsl_amount` extracts each of `AMOUNT`'s nine groups with its own `regexp_extract`, about 4.6 µs per value.
  Released helpers never change (ADR-0044).
- The profiler instead extracts the nine groups once, as a struct (`regexp_extract` with names, about 0.6 µs). It
  applies the macro's rule for parentheses and signs, and then calls the DSL's own `dsl_amount_body`.
- The patterns (`AMOUNT`, the grouping rules) and the body are the DSL's. Only the sign rule is restated.
- **A test runs every `parse_amount` example of the DSL, plus twenty more, through both and requires the same
  answers.**
- The currency comes from the same groups: the symbol or code before or after the number, mapped to ISO 4217 (`₹`,
  `rs`, `inr` → INR; `us$`, `usd` → USD; `€` → EUR; `£` → GBP; and AED, SGD, AUD, IDR, BRL). A bare `$` names no
  currency, so a column with one has no `currency`.

### 5. Cost
- On the build server (2 ARM cores, two DuckDB threads), a million rows × 20 columns (integers, decimals, dates, two
  amount columns, text) take 33 s, against 12 s for the basic profile.
  - Pass 1 takes 18 s; pass 2 takes 12 s.
  - Amount columns cost most even after §4.
- The panel setting `wheels.profile_full_scan_rows` (default 10 million) says so.
- The spec's 50 million rows read in full is within the setting's range. The default stays, because of the time
  above.

### 6. The mapping worker
- `PROFILE_TYPES` gains `amount` and `json`.
- An amount fits decimal and money fields as a plain number does (1.0).
- When the profile read every value with the other decimal mark than the organisation's locale, the rule draft's
  `parse_amount` uses a locale with that mark (`decimal_comma` → `de_DE`, `decimal_point` → `en_US`).
- **The model still sees metadata only.** Type, format, missing share and distinct estimate go to the model. The
  range and `top_values` are customer values and stay out of prompts until masking (P2-T3b, plan D6).

### 7. D-02
- The profile panel labels the new types and shows an amount's decimal mark ("1.234,56") and currency.
- A "Most frequent" column shows the first three top values with their counts, and all twenty on hover.
- The histogram is not drawn yet.

## Consequences
- `control_api` depends on `dcs_dsl`, the DSL itself. Import-linter D3 still keeps the Model Gateway out of it.
- **Top values are customer data**, stored in the tenant's own `column_profile` like the range already is, and
  served to `studio:read` roles as the rows are (D-02).
- A column that was text in a basic profile (`₹1,200`) is an amount in a full one. The mapping's fit for such a column
  rises from 0.6 to 1.0.
- **Pass 2 reads the parts twice**, so the full profile costs about three times the basic one.

## Alternatives considered
- **Use `dsl_amount` as it is:** the first version did, and spent 80 % of the profile in it (a million rows ×
  20 columns took 81 s on the PC, 173 s with all candidates). A faster helper would need a new name in both engines
  and a tenant migration (ADR-0044), for the profile's sake only.
- **Make Excel serials and Unix times the type:** wrong for every quantity, amount and ID column in that range.
- **Histograms from the sample's range:** one pass less, but values outside the sample's range would pile into the
  edge bins, and `from`/`to` would not be the column's range.
- **Approximate top counts (`approx_top_k` alone):** DuckDB's gives no counts.
