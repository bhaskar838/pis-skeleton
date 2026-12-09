# ADR-0064: The DSL's remaining value functions
- Status: Accepted (P2-T5b1). Extends ADR-0043; the row-level parts of §6.4 follow in P2-T5b2
- Date: 2026-12-10
- Spec references: §6.4 (the DSL's functions), §14 (property tests, `dcs_dsl` ≥ 95 % branch coverage); Phase 2 plan
  P2-T5b; ADR-0043 (the language and its compiler), ADR-0044 (a released helper never changes its body), ADR-0046
  (`ref`, compiled by `dcs_transform`)

## Context
P2-T5a built the core of the Transform DSL (ADR-0043). SPEC §6.4 names more:
- **Functions of one row's values**: `parse_datetime`, `excel_serial_to_date`, `date_trunc`, `regex_extract`,
  `regex_replace`, a regex test, `split_part`, `nullif`, `map_values`, `gstin_norm`, `if_`, `is_null`, `sum_cols`.
- **Things that change which rows there are, or read other data**: `filter`, `unpivot`, `lookup`.

`filter` is already in the Mapping Spec: `row_filters`, in contract v1, compiled by `dcs_transform`, which leaves
out a row when any of its expressions is true. But the DSL had almost nothing that gives a `bool`, so a filter could
hardly be written. The other two do not fit in one field's expression:
- `unpivot` turns one row into many.
- `lookup` reads another dataset of the tenant.

They belong in the Mapping Spec beside the field expressions, which is a contract change (CLAUDE.md: a new version of
the contract and an ADR). `ref` was already built in P2-T9b1: `dcs_transform` resolves it, because it reads core
tables (ADR-0046).

## Decision
### 1. Two tasks
- **P2-T5b1** (this ADR): the value functions, the regex subset they share, property tests and coverage.
- **P2-T5b2**: `unpivot` and `lookup`, with the Mapping Spec contract change, its ADR and version bump. SPEC writes
  `lookup(dataset, key_expr, value_col)`; the plan is `lookup(dataset, key_column, key, value_column)`, since a
  dataset can have more than one key. It reads a tenant dataset that the transform worker brings into the same
  DuckDB, so a lookup never reaches a database by name.
- **Row filters** need nothing more: with this task's functions they can be written, as in SPEC's example
  `regex_match(col("Particulars"), "^(Total|Grand Total)")`. The proposer writes them in P2-T6b.

### 2. The functions
As in ADR-0043, a value that cannot be read gives null, never an error.

| Function | Result |
|---|---|
| `parse_datetime(x, fmt[, zone])` | A `timestamp` (with time zone). The format adds `%H` (0–23), `%I` with `%p` (1–12 with am/pm, `a.m.` too), `%M`, `%S`, `%f` (fractions, cut to microseconds) and `%z` (`Z`, `+05:30`, `+0530`, `-05`) to `parse_date`'s parts, with `:` and `T` as separators; or the name `ISO 8601` (date, optional time, seconds, fraction and offset). Without `%z` the time is local to `zone`, one of 21 fixed IANA names (`Asia/Kolkata`, `Europe/London`, `America/New_York`, ...; default `UTC`). Years 1900 to 9998. |
| `excel_serial_to_date(x)` | A spreadsheet's day number (text or a number) as a date: 1 is 1900-01-01; 60, the 29th of February 1900 that Excel counts and that never was, is null; the time of day is dropped; up to 9999-12-31. |
| `date_trunc(unit, date)` | The first day of the `day`, `week` (Monday), `month`, `quarter` or `year`. |
| `regex_match(x, pattern)` | Whether the pattern is found in the text. |
| `regex_extract(x, pattern[, group])` | The first match, or one of its groups (by default group 1 if the pattern has groups, else the whole match); null when nothing matches or the group is empty. |
| `regex_replace(x, pattern, replacement)` | Every match replaced; `\1` .. `\9` and `\0` (the whole match) in the replacement; null when nothing is left. |
| `split_part(x, separator, n)` | The n-th part, counted from 1, or from the end with -1; parts 1 to 100 either way; null for an empty part. |
| `nullif(a, b)` | Null when `a` equals `b` (`nullif(col("Qty"), "-")`). |
| `map_values(x, {"Y": true, ...}[, default])` | The value of the key that `x` matches, comparing trimmed and lower case. A value that is there but matches no key gives the default, or null. A null `x` stays null. A map whose values and default are all null always gives null, so its type is `null` (it fits any field). |
| `gstin_norm(x)` | An Indian GSTIN without spaces or hyphens, upper case, when its form and its check character (base-36) are right; null otherwise. |
| `if_(condition, a, b)` | `a` when the condition is true, otherwise `b` (also when it is null). |
| `is_null(x)` | Whether the value is null (blank text is null). |
| `sum_cols(a, ...)` | The sum, nulls counted as 0; null when every value is null. `int` when every argument is `int`, otherwise `decimal`. Null when a value is 10^26 or more in size, or an `int` sum leaves bigint. |

The `regex_` functions take the pattern, and `parse_datetime` its format and zone, as text written in the expression;
`split_part` its separator and part, `regex_extract` its group. They are checked when the expression is checked.

### 3. Maps
`{"key": value, ...}` is a new kind of expression, written only as `map_values`'s second argument:
- Keys are text, not blank, and different once trimmed and lower-cased.
- Values are written out (text, numbers, `true`, `false`, `null`) and share one type with the default; `""` is null.
- At most 100 entries; braces count towards the 24 levels of nesting.

Keys and values go into the SQL as bound parameters, like every other value.

### 4. Regular expressions
DuckDB's regular expressions are RE2's; Postgres has its own. The DSL accepts a subset both read the same way
(`dcs_dsl.regex`):
- **Accepted**: literal characters, `.` (not a line break), classes with ranges between ASCII characters, `\d \w \s`
  and their negations as ASCII classes (`\s`: space, tab, line breaks, no-break space), escaped punctuation, groups
  (`(...)` and `(?:...)`, at most 9 that capture, 10 deep), alternation, greedy `* + ? {n} {n,} {n,m}` (at most 100),
  `^` at the start, `$` at the end, `(?i)` before everything. At most 200 characters.
- **Refused, with the place**:
  - back-references, look-around, named groups and named classes: not in both engines;
  - lazy and possessive quantifiers;
  - a repetition inside a repeated group (`(a+)+`): Postgres can take exponential time on it;
  - a backslash in the text matched or in a replacement;
  - a pattern that can match empty text: the engines step over empty matches differently.

The checker writes the pattern again in a canonical form (`\d` → `[0-9]`, `.` → `[^\n]`) and the compiler binds that
form as a parameter. RE2 runs a bound pattern as fast as a constant one.

One difference remains, and is documented rather than hidden: when the same text matches two alternatives at the same
place (`(a|ab)`), RE2 takes the first and Postgres the longest. Loads and dry runs both run in DuckDB, so they agree
with each other; only the Postgres copy of a helper could differ.

### 5. Timestamps
- The two engines agree on `make_timestamptz` for each zone in the table, including local times that a change to
  summer time skips or repeats; the examples pin those cases.
- A zone outside the fixed table is refused, so a tenant database's time zone data never decides what is accepted.
- Years 1900 to 9998 keep every zone's result inside both engines' ranges.

### 6. Weights, and a rewrite DuckDB does
New weights follow ADR-0043's rule, the number of copies of an argument after DuckDB expands the macros:
- `parse_datetime` 73, `gstin_norm` 45;
- `excel_serial_to_date` 12 for text and 6 for numbers;
- `map_values` 2 for the value with a default (the null check and the lookup), 1 without, 1 for the default;
- `sum_cols` 2 per decimal and 4 per int argument;
- 1 for the rest.

The property tests found a copy the weights did not count. DuckDB rewrites a simple `CASE x WHEN a THEN ... WHEN b
...` into `CASE WHEN x = a ... WHEN x = b ...`, so `x` is copied once per branch. Three released helpers had one:
- `dsl_bool`, with 12 words, which made `cast(email_norm(phone_e164(col("t"), "DE")), bool)` (weight 329) take 11
  seconds;
- `dsl_month_name`, with 12 months;
- `dsl_minor`, with 4 exponents.

A dialect primitive, `lookup`, now writes these:
- **DuckDB**: a list lookup that reads `x` once, `[v1, v2, ...][list_position([a, b, ...], x)]`. It gives null when
  nothing matches, as the CASE does. The same expression now takes 1.2 seconds.
- **Postgres**: the same `CASE`, byte for byte. Postgres evaluates the operand once, and the bodies released in tenant
  migration 0009 keep their text (ADR-0044; `test_migrations` checks it). Only the TEMP macros that each DuckDB
  connection installs change, and the examples show that they give the same values.

`map_values` compiles the same way.

The weight bounds copies, not time, and time per unit of weight differs by helper. Measured on a developer PC, the
heaviest shapes the generator found were:
- `phone_e164(phone_e164(...))`, weight about 3,900: under 5 seconds;
- `parse_date(gstin_norm(...))`, weight about 4,700: 10 to 19 seconds.

Mappings that make sense stay far below these: `parse_datetime(concat(col(...), " ", col(...)), ...)` weighs about
600. Calibrating weights by measured time is P2-Q7.

### 7. Tenant helpers
Tenant migration `0010` installs the ten new helpers (`dsl_parse_datetime`, `dsl_serial`, `dsl_gstin` and those they
call) in each tenant database. The helpers released in `0009` keep their bodies; `test_migrations` checks both.

### 8. Tests
- **Examples**: every function has cases in `examples.py`, which run in DuckDB (unit) and Postgres 16 (integration):
  410 in all.
- **Properties** (`test_properties.py`, Hypothesis, 100 examples each, no example database):
  - well-typed expressions of every type, built from every function up to three calls deep, run over rows of awkward
    values (blanks, no-break spaces, Indian grouping, the largest bigint) without failing the statement, and give
    values of their type (those up to weight 1,000, to keep the suite at about 20 seconds; `test_duckdb` times the
    heaviest allowed);
  - their canonical text checks the same as the original;
  - damaged expressions, random text, random patterns and random formats are refused with the module's own error and a
    position, or work;
  - in the integration suite, DuckDB and Postgres give the same values for generated expressions, and agree on whether
    any accepted pattern matches.
- **Coverage**: `dcs_dsl` keeps ≥ 95 % branch coverage (100 % at this task).
- **A load**: `dcs_transform`'s loader test loads payments, whose `paid_at` is required, through `parse_datetime`;
  a time that does not parse is quarantined as `unreadable`, an empty one as `required`.

## Consequences
- The model sees the functions its prompt lists. `map_fields@v3` lists those of P2-T5a, so the new ones reach it
  with `map_fields@v4`, whose recorded benchmark run is billed (P2-Q6). Until then, the proposer can write them in rule
  mappings: `parse_datetime` for timestamp fields comes with P2-T6b.
- Adding a zone, a regex feature or a function follows ADR-0043: checker, helper, compiler, examples, weight, and a
  tenant migration for a new helper.

## Alternatives considered
- **Passing patterns through to each engine unchecked**: the same Mapping Spec could then match differently in a
  load and in a check against stored rows, and a hostile pattern could make Postgres backtrack for minutes.
- **One regex engine in both places** (an RE2 extension for Postgres): not available on managed Postgres.
- **The tenant's own time zone database for any IANA name**: what is accepted would then depend on each database's
  zone files; a fixed table is checked by the examples in both engines.
- **`case_when` with any number of branches instead of `if_` and `map_values`**: nested `if_` covers it, and
  `map_values` is what source codes (`Y`/`N`, status words) need.
