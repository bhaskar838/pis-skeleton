# ADR-0043: The Transform DSL and its compiler
- Status: Accepted (P2-T5a)
- Date: 2026-12-08
- Spec references: §6.4 (the Transform DSL is "the only thing the LLM may output for transforms"; "parsed by a Lark
  grammar and type-checked against the CBM field type. It compiles to SQL. There is no `eval` and no arbitrary
  Python"), §0 rule 4 (LLM output is a spec, never code), §13 (prompt injection through data), §14 (property tests,
  `dcs_dsl` ≥ 95 % branch coverage); Phase 2 plan D2; ADR-0041 (the CBM as code)

## Context
A Mapping Spec says, for each CBM field, how to compute it from a dataset's columns. The model proposes those
expressions and people edit them in the Workbench, so the language must be small, checked before anything runs, and
impossible to turn into code. The same expression runs in two engines: DuckDB reads Bronze files into silver tables,
and Postgres works inside the tenant database (silver to core, dry-runs on stored samples). If the engines disagree on
"1,00,000.50" or "05-Aug-72", the same Mapping Spec gives different data depending on where it ran.

## Decision
### 1. The language
- An expression is a call `name(arg, ...)`, text in double quotes with JSON escapes, a number (`-12`, `2.50`; no
  exponent), `true`, `false`, `null`, or a bare name (only as the type in `cast`). Lark (MIT) parses it with an
  LALR(1) grammar, which builds the tree without recursion. Limits: 2,000 characters, calls nested at most 24 deep
  (checked before parsing), 32 arguments, whole numbers within bigint, decimals within decimal(38,10). Text cannot
  hold `\u0000` or a lone surrogate (Postgres cannot store them).
- Every node keeps its line and column; every error (`DslError`) has a message, a line and a column, for the
  Workbench editor and `POST /v1/dsl/validate` (P2-T13b). `unparse` gives the canonical form.
- Types: `text`, `int` (bigint), `decimal` (decimal(38,10)), `bool`, `date`, `timestamp`, `uuid`, and `null` for a
  bare null. Each CBM field type has a DSL type (`money` is `int`, minor units; `enum`, `country`, `currency` and
  `secret` are `text`; `ref` is `uuid`). An expression fills a field when its type is the field's, `null`, or `int`
  for a `decimal` field.

### 2. Functions of P2-T5a
A value that cannot be read gives null, never an error: the loader (P2-T9b) then quarantines the row when the field
is required or when a non-blank source cell gave null.

| Function | Result |
|---|---|
| `col("Name")` | The column, by its exact name in the dataset (a close match is suggested when it is not there). Blank text (only spaces, tabs, line breaks, no-break spaces) is null. |
| `lit(v)` or `v` | The value, always a bound parameter. `""` is null; `" "` stays a space. |
| `cast(x, type)` | text to `int` (`12`, `-7`, `12.0`), `decimal` (`12.50`, `.5`), `bool` (true/t/yes/y/1/on, false/f/no/n/0/off), `date` (ISO `yyyy-m-d`), `text`; int to text or decimal; bool and date to text (dates as `yyyy-mm-dd`, whatever Postgres's DateStyle). Nothing else: `decimal` to `int` is not a cast (rounding money is `to_minor`). |
| `trim`, `lower`, `upper` | Trim removes the blank characters above at both ends and gives null for nothing left. |
| `title(x)` | Each word between spaces gets an upper-case first letter and lower-case rest (`jOHN o'neil` → `John O'neil`). |
| `coalesce(a, ...)` | The first non-null; the arguments share one type (`int` widens to `decimal`). |
| `concat(a, ...)` | Text joined, nulls skipped; null when nothing is left. |
| `parse_date(x, fmt)` | `%d %m %Y %y %b %B` with separators `/ - . , space`; month names in English (`sep` and `sept`); `%y` 00–68 is 20xx, 69–99 19xx (as `strptime`); a trailing time (`15/08/1947 10:30 AM`) is ignored; numbers written together (`%Y%m%d`) take two digits each; impossible dates (`29/02/2023`, `31/04/2024`) are null. |
| `parse_amount(x, locale)` | Grouping with a decimal point (`en_*`: `1,000,000`, Indian `1,00,000.50`, `12,34,56,789`) or a decimal comma (`de_DE fr_FR es_ES it_IT nl_NL pt_BR id_ID`: `1.000,50`, `1 000,50`); negatives `-500`, `500-`, `(500)`, `500 Cr` (`Dr` is positive); currency marks before or after (`Rs.`, `₹`, `INR`, `$`, `USD`, `€`, `£`, `AED`, `Dhs`, `SGD`, `AUD`, `Rp`, `R$` and the like); the Indian `/-`. Anything else, including wrong grouping (`1,2345`), is null. More than 10 decimals round half away from zero. |
| `to_minor(amount, currency)` | Minor units as bigint: ISO 4217 exponents (0 for JPY and 16 others, 3 for BHD KWD OMR …, 4 for CLF and UYW, 2 for every other three-letter code), rounded half away from zero (`2.005` INR → 201). Null for an unknown currency or an amount of 9 × 10^14 or more. |
| `phone_e164(x, region)` | E.164 from a number written with `+`, `00`, the trunk prefix (`098…`), the bare national number or the country code without `+`; `(0)` after the country code is dropped. Regions: IN GB IE US CA AE SG AU DE FR (country code, national length, trunk). Text other than digits, spaces and `+()./-` (an extension, words) gives null. |
| `email_norm(x)` | Trimmed, lower case, `mailto:` dropped; null unless it looks like `local@domain.tld` within 254 characters. |
| `hash_id(a, ...)` | A source key when none exists: SHA-256 (hex) of the arguments as text joined by U+001F, a null written as U+001E; null when every argument is null, so rows without any key never share one id. |

The rest of §6.4 and the property tests: the value functions in ADR-0064 (P2-T5b1); `filter`, `unpivot` and `lookup`
in P2-T5b2.

### 3. Compilation
- `check` turns the tree into a typed tree; `compile_expr` / `to_sql` turn it into one SQL expression for a dialect:
  DuckDB, or Postgres with a schema. What reaches the SQL: values as `CAST($n AS type)` parameters (several
  expressions of one statement share a `Params`), column names as quoted identifiers taken from the dataset's own
  column list, and constants the compiler builds from its fixed tables (date patterns, phone regions, currency
  codes), never containing a NUL or a backslash.
- Each function compiles to a call of a helper `dsl_*`. `install(dialect)` gives the statements that create them:
  TEMP MACROs on a DuckDB connection, and in Postgres `LANGUAGE sql IMMUTABLE PARALLEL SAFE` functions with SQL-standard
  `RETURN` bodies, which Postgres resolves when they are created (no `search_path` at run time). The bodies are
  written once; a few primitives differ by engine: `trim`/`btrim`, `regexp_matches`/`~`, `regexp_extract`/
  `regexp_match`, `TRY_CAST`/`CAST`, `sha256`/`encode(sha256(convert_to(...)))`, and the word loop of `title`.
- Patterns are anchored and use the subset RE2 (DuckDB) and Postgres regular expressions share, and they are written
  so a value has only one way to match: then both engines capture the same groups. Postgres does not promise
  short-circuit `AND`, so a cast is only reached inside the `CASE` branch whose pattern matched; DuckDB uses
  `TRY_CAST` there as well. Dates are checked with arithmetic (days in month, leap years) before `make_date`.
- DuckDB expands macros in place, so an argument used n times in a body is copied n times. Each typed node carries a
  weight that bounds its size after expansion, and an expression heavier than 10,000 is refused as too complex: a
  hostile expression cannot make the planner do unbounded work.

### 4. One table of examples
`dcs_dsl.examples` holds 225 cases (expression, row, expected value), at least one per function and branch:
Indian grouping, `Cr`, `(500)`, leap years, `%y` pivots, phones from five countries, hashes computed with
`hashlib`. The unit tests run every case in DuckDB; the integration tests run the same cases against Postgres 16, so
a change that makes the engines differ fails CI.

## Consequences
- Tenant databases need the helpers: P2-T9a/T9b installs them in the tenant `mapping` schema (a tenant migration),
  and the transform worker installs the macros on each DuckDB connection.
- Upper and lower case outside ASCII follow each engine's Unicode tables; Postgres's depend on the database locale
  (`en_US.UTF-8` in our images). The examples cover accented Latin letters; a letter whose case mapping differs
  between the two (`ß`) is not promised to match.
- Adding a function means: checker entry, helper body, compiler entry, examples, weight. A change to a helper body
  is a change to tenant data; once released, a body only changes with a new helper name and a tenant migration.

## Alternatives considered
- **A Python interpreter of the tree**: row by row, slow on million-row files, and closer to running model output
  than compiling to a fixed set of SQL helpers.
- **Python UDFs registered in DuckDB, PL/Python in Postgres**: slow in DuckDB and an untrusted language in tenant
  databases.
- **Writing the SQL for one engine and transpiling with sqlglot**: removes neither difference that matters here
  (regex dialects, cast errors, case evaluation); the shared example table is still needed, and the helpers stay
  readable.
- **Errors instead of nulls for unreadable values**: one bad cell would fail a whole load; the loader's quarantine
  records the row and the reason instead.
