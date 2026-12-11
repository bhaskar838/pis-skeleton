# ADR-0081: The corpus accepted by a scripted review, and what loading it found
- Status: Accepted (P2-T16). Amends ADR-0046 (which columns count as a field's value), ADR-0062 (the dry run's
  presence check) and ADR-0067 (`tally_ledger_entries` version 2)
- Date: 2026-12-11
- Spec references: §6.4 (mapping proposals), §14.5 (the corpus); Phase 2 plan §5, first acceptance criterion

## Context
Phase 2's first acceptance criterion: "every corpus dataset reaches `ACCEPTED` (auto or after scripted review) and
loads into core without errors". The benchmark (ADR-0059, ADR-0080) measures how often the step picks the right
target and fields. It does not show that the version it proposes, or the one a person makes of it, compiles and
loads. Nothing yet wrote down what that person does.

The corpus has 166 labelled tables. 99 name a CBM entity. The other 67 are a file's metadata, a parser's set-aside
rows, or files that say nothing of their rows (the chaos set): a person rejects those, and none can be `ACCEPTED`.

## Decision
### 1. The scripted review is a file, and a test runs it
`tests/mapping_benchmark/test_acceptance.py` maps each of the 99 tables as the worker does: a template first, else
the rules and the recorded model answer of its shape (as `test_mapping_step` replays them). It then counts each one
in one of four ways:

- **Accepted without review**: the version is `AUTO_ACCEPTED`, its target is right and its dry run passes.
- **Accepted as proposed**: the same, but the version waits for a person, who accepts the draft as it is.
- **Accepted after review**: what a person would change in the Workbench, written in `review.json` and keyed by
  the table's shape. Applied to a spec built from the table's labels, it must give a passing dry run. Each entry says
  why. An entry may name the rows it expects quarantined, when nothing in those rows tells them apart.
- **Waits**: the table cannot load until a later phase builds something, or until a person supplies what the file
  does not say.

"Loads" means the dry run passes (ADR-0062). The dry run is the compiled spec's own queries over the dataset's first
1,000 Bronze rows, with four assertions: values parse, keys are unique, rows load, totals reconcile. Every corpus
table is smaller than 1,000 rows, so the dry run reads each one whole.

The test fails in four cases:
- a table neither loads nor has an entry;
- an entry no table needs any more;
- a table loads as proposed while its entry says it waits;
- fewer tables than the floor (40) are accepted without an edit. The floor may only rise.

A table whose parser needs a program that is not installed (Access needs mdbtools) is skipped only where the
program is missing. CI and the build server have it.

### 2. A to_minor's currency does not make a value present
The dry run's presence check (ADR-0062) counts a field present when any Bronze column it reads is filled. A field
that is present but empty after its expression counts as a value that did not parse (`unreadable`), and its row is
quarantined. `to_minor(amount, currency)` reads the currency column too. So a failed payment's blank fee next to a
filled currency counted as an unreadable fee.

A field's columns are now `values_in(expr)`: the same as `columns_in`, except that a `to_minor` contributes only its
amount's columns. The currency says how to read the amount, not whether there is one.
`test_a_blank_amount_next_to_its_currency_is_no_amount` covers it.

### 3. `tally_ledger_entries` version 2
Version 1 wrote the line's amount to its debit or its credit, and `null` to the other side. The presence check counts
that empty side as unreadable, because the amount column it reads is filled, so every line of every Tally day book
was quarantined. A released template never changes (ADR-0067). Version 2 writes `cast(lit(0), decimal)` to the other
side. The three day-book ledgers now load as proposed, and their review entry is gone.

## Measured (the replayed step and the scripted review)
With `map_fields@v4`'s recorded answers (P2-T14b; with v3's, 27 tables loaded as proposed and 52 entries were
needed):

| | Tables (with mdbtools: CI, the build server) | Without it (the 3 Access tables skipped) |
|---|---|---|
| Accepted without review | 4 | 3 |
| Accepted as proposed | 37 | 37 |
| Accepted after review (45 entries) | 54 | 53 |
| Waits | 4 | 3 |

Of the 3 Access tables, `Parties` is accepted without review (as `party`, its label), `Bills` after review and
`BillItems` waits.

The tables that wait:

| Table | Why it waits |
|---|---|
| `b_kesari_naturals/influencer_payments.xlsx` | No column dates the agreements, and a bill, an expense and a payment each need a date. A person must supply one; the review cannot invent it. |
| `b_kesari_naturals/products.json`, `variants` | A variant names its product only by its place in the file. That reference is entity resolution's (Phase 7). |
| `b_kesari_naturals/supplier_invoice.eml`, `invoice_KN-2291.csv` | The lines' bill is the e-mail they came with, another dataset (Phase 7). |
| `c_arjun_traders/billing_2016.mdb`, `BillItems` | An item's bill is a row of the Bills table, another dataset (Phase 7). |

So 95 of the 99 tables reach `ACCEPTED` and load, and 4 wait for Phase 7 or for a person. The criterion's wording,
"every corpus dataset", is not met for those 4. The gate report lists them as a deviation, and P2-Q10 asks the
founder whether they may wait.

## Found, and not changed here
- **Small tables' distinct counts are estimates.** The profiler's key search uses `approx_count_distinct` (HyperLogLog).
  On a 30-row table it read the FY2023-24 day book's 30 distinct GUIDs as 28. The template's key check therefore
  failed, and that file goes through the rules (its review entry gives the voucher's date and type). Counting
  exactly below some row count would change every stored profile's numbers and their snapshots. It is a known issue
  in the Phase 2 gate report, for the next profiler change.
- **A Shopify export repeats a SKU within one order and gives no line number.** Two such rows have identical keys, and
  nothing in them tells them apart. The review keys lines by order, status, SKU and name, and expects those 2 rows
  quarantined as `duplicate_key`.
- **A date column written two ways has no profiled format.** The members workbook writes dates of birth day
  first and as ISO dates, so the profile reads the column as text and the rules leave it out. The model sees a date
  of birth only as `9999-99-99`: v3's answer read both ways, v4's only ISO, and half the rows would be quarantined.
  The review reads both. A profile that records each format a column uses would let the rules write it; that is the
  next profiler change too.
- **The generic `invoice_register` template keeps a status as written** (`lower(trim(...))`). "Sent" and "Part paid"
  are not CBM statuses, so the review maps them. A template version with a value map belongs with the next template
  release, not in this gate.

## Consequences
- The first acceptance criterion has a test that runs in CI with the other benchmark tests, in about a minute.
- A mapping change that stops a table loading fails the build, and so does one that makes an entry unneeded.
  `review.json` keeps up with the step.
- The review is written against the labels, not against what the model happened to answer. A new recorded run
  changes which tables need an entry, and the test says which: v4's (P2-T14b) made 8 entries unneeded and needed 1
  new one, the members' dates of birth.
- The count of tables accepted without an edit is a floor, like the benchmark's: 40, which holds without mdbtools
  (41 of 99 with it).

## Alternatives considered
- **Load each table into a tenant DB end to end.** That proves the same compiled queries, at many times the cost.
  The dry run runs those same queries without the writes. The E2E test covers the full path once.
- **Count the 67 tables with no entity as rejected and so "decided".** The criterion says `ACCEPTED`. Rejecting them is
  right, but it is a different outcome, so they are reported apart rather than counted toward it.
