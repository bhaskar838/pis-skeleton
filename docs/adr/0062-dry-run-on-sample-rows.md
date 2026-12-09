# ADR-0062: The dry run on sample rows
- Status: Accepted (P2-T7a the engine, P2-T7b the wiring). Changes ADR-0050's step 1: an auto-accepted version is
  stored as a draft first and accepted after its dry run
- Date: 2026-12-09
- Spec references: §6.4 step 4 (validate: dry run on a 1,000-row sample, DQ assertions) and step 5 (decide);
  §9 D-03 (dry-run preview); Phase 2 plan D8, D11, P2-T7; ADR-0046 (the compiler and its quarantine codes),
  ADR-0049 (proposals)

## Context
Until now a proposed version was "dry-run" by compiling it: the contract, the CBM and the DSL's type check. A spec
that compiles can still load nothing useful:
- a key that is not unique;
- a date format that fits no row;
- a required field that is always empty;
- a grand total loaded as one more row.

SPEC §6.4 asks for a run on 1,000 sample rows with assertions, such as totals reconciling and dates parsing at
98 % or more. The Mapping Workbench (D11) needs the same run, live, with the rows before and after.

## Decision
### 1. The engine: `dcs_transform.dry_run`
- **The sample** (`sample`): the dataset's first rows, in row order, from its Bronze parts, written as one local
  Parquet file.
  - It is deterministic and cheap: a dataset's first row group holds up to 65,536 rows.
  - It is not random. The profile (§6.2) already covers every row for statistics; the dry run checks that the
    mapping works on real rows.
- **The run**: the compiled queries, exactly as a load runs them (ADR-0046), over the sample, in the same locked
  DuckDB (no network, no other files). The stage rows go to temporary tables and are counted; nothing is written.
- **Per entity**: rows after the row filters, rows that would load, quarantine reasons by code, and for each typed
  field how many values were present and how many did not parse or are not allowed. For each amount field, the
  total over all rows and over the rows that load.

### 2. Four assertions
Each failure gives a reason a person can act on. A reason holds field names and counts, never a cell value.

| Assertion | Passes when |
|---|---|
| `values_parse` | at least the pass mark of each typed field's present values parse and are allowed: dates, numbers, yes/no, enum values, country and currency codes (the SPEC's "dates parse ≥ 98 %", for every typed field) |
| `keys_unique` | every target row has a source key, and no two share one |
| `rows_load` | at least the pass mark of the target's rows load (and the row filters leave some) |
| `totals_reconcile` | the loaded rows carry at least the pass mark of each amount total, and the first or last row with an amount is not the sum of all the others (at least four of them) |

- **The total row** is a heuristic. A grand total sits at an end of the table, and four or more amounts rarely
  add up to one of them by chance (three often do: 100 + 200 = 300). Subtotals per group are not found; row filters
  for them are P2-T6b.

### 3. Values stay where they belong
- `DryRun.summary()` holds counts, names and results only. It is what may travel through a workflow's history and
  be stored with a version.
- `preview` rows (the sample's columns before, the target's fields after, and the reasons) are produced only when
  asked for, for the Mapping Workbench (D11, P2-T13b). They are never passed on.

### 4. Panel values
- `fuel_lines.dry_run_sample_rows`: 1,000 (100 to 10,000).
- `fuel_lines.dry_run_pass_percent`: 98 (50 to 100). One mark serves values, rows and totals, so it is one number
  to explain.

### 5. Where it runs (P2-T7b)
The dry run needs Bronze rows. The mapping worker holds the Model Gateway and has no Bronze access, and it keeps
none. The transform worker already reads Bronze with tenant-scoped checks and has no gateway (plan D4), so it runs
the dry run too. `MappingWorkflow` becomes:
1. `mapping.map_dataset` stores every new version as a **draft**. The decision it used to apply at once (τ_auto met,
   compiled, nothing forcing review such as a spent budget) is kept in a new column, `auto_acceptable`, written
   with the version and never changed (tenant schema 0009, CBM 0.8).
2. `transform.dry_run` runs the stored version (of any status: `compile_spec(trial=True)`) on the dataset's first
   rows. It copies only the Bronze parts that hold them. It writes the summary and the pass mark to the version's
   `dry_run` column, and returns whether it passed and the failed assertions' reasons. A version that cannot run
   (it does not compile for this dataset, its Bronze is missing or too large) is refused; the column keeps why.
3. `mapping.decide_version` accepts the draft (`AUTO_ACCEPTED`, with an audit event and a live event) when it is
   auto-acceptable and its stored dry run passed. Otherwise it stays a draft for review, with the reasons in the
   result's `problems`. A retried decision finds it decided and writes nothing more.
4. An auto-accepted version starts its load, as before (ADR-0050).

- **Its own queue, `dry-run`.** The transform worker runs one load at a time (memory), and a load can take hours.
  The same process polls a second queue, `dry-run`, two at a time, each with one thread and 256 MB: a sample is at
  most 10,000 rows. A mapping never waits behind a load.
- **Values stay in the tenant DB.** The summary holds amount totals, which are business figures. They are kept in
  the tenant's database with the version; the workflow's history gets only passed/failed and the reasons (field
  names, counts, shares).
- **Older runs.** A workflow started before this change keeps its old path (`workflow.patched`), and a version an
  older mapping stored as `AUTO_ACCEPTED` still loads.

## Consequences
- Specs that compile but cannot load stop being accepted without review: duplicate keys, wrong date formats and
  totals loaded as rows.
- The first rows decide. A problem that starts at row 5,000 passes the dry run, and the load quarantines those rows
  with a reason, as before (ADR-0046).
- A dataset with fewer rows than the sample is checked in full.
- Totals are checked within one dataset. Totals across datasets (invoice lines against invoices) are data quality,
  P7.

- A new version is accepted a few seconds later than before (one Bronze part's download and a DuckDB run). While
  the transform worker is down, new versions wait as drafts, and their loads wait anyway.
- The Workbench (P2-T13b) and the review queue (P2-T8) read `dry_run` to show why a version waits.

## Alternatives considered
- **A random sample**: rows spread over the file find problems in later rows, but cost a read of every part and
  change from run to run. The workbench's live preview must be fast and stable (D11: under 3 s).
- **The dry run inside the mapping worker**: simpler wiring, but the process that talks to the model would read
  every tenant's Bronze. It reads only profiles today.
- **The dry run on the `transform` queue**: one queue for the worker, but a dry run would wait behind any running
  load, across tenants.
- **Store the version as `AUTO_ACCEPTED`, demote it when the dry run fails**: no new column, but the version would
  be live, and loadable, before it was checked.
- **The summary in the workflow's history**: no write from the transform worker, but amount totals would sit in
  Temporal's database, outside the tenant's.
- **A separate pass mark per assertion**: three panel values that move together in practice.
- **Strict totals** (to the paisa): one quarantined row in a thousand would fail every amount field. The pass mark
  allows what the other assertions already allow.
