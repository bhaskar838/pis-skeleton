# ADR-0054: Inclusion dependencies across a tenant's datasets
- Status: Accepted (P2-T1b2)
- Date: 2026-12-09
- Spec references: §6.2 (relationships: inclusion dependencies across datasets of the same tenant, with a containment
  score); ADR-0021 (a dataset is profiled once, in a locked DuckDB), ADR-0053 (keys, the PII class)

## Context
§6.2 asks the profile for foreign-key candidates, with a containment score. A candidate is a column whose values are
(nearly) all values of another dataset's key, such as `orders.cust_code ⊆ customers.code`.

A profile sees one dataset. The datasets it should be compared with were profiled earlier, and their Bronze parts
are no longer local. Reading them again for every new dataset would cost a download and a scan of each dataset the
tenant has.

## Decision
### 1. Signatures, written with the profile
While a dataset's parts are local, the profile also writes a **signature** for each column that may refer to a key.
They go in `raw_registry.column_signature` (tenant migration 0007, CBM version 0.6).
- **A sample** of about 1,024 distinct values, stored as the MD5 hashes of their trimmed, upper-case text.
  - DuckDB's fast `hash()` picks about four times as many values uniformly.
  - Only those are hashed with MD5, and the smallest 1,024 hashes are kept.
  - The sample need only be uniform: it is compared with a key's full filter, not with another sample.
- **A Bloom filter** for each single-column key: every distinct value's MD5, at seven positions from the two 32-bit
  halves of its first eight bytes (DuckDB's `md5_number_upper`).
  - 9.6 bits per value give about 1 % false positives. A million keys take 1.2 MB.
- **MD5**, because a stored signature must still compare after a DuckDB upgrade, and DuckDB makes no such promise
  for `hash()`, which only picks values.

**Which columns.**
- Integer or text, at least five distinct values, at most 64 characters on average, and neither free text nor a
  postal address.
- **Never sensitive data** (PAN, Aadhaar, bank accounts, health): no hash of theirs is stored.
- Other columns' hashes stay in the tenant's own database, which already holds their values. The read-only role
  (the data-api) cannot read them: no page needs them.
- A whole number is a measure unless its header names an identifier (*id*, *code*, *no*, *number*, *ref*,
  *account* ...) or it is a key.

### 2. Containment, after each profile
- The containment of a column in a key is the share of the column's sampled values that the key's filter holds.
  With 1,024 values its standard error is at most 1.6 points; false positives add about one.
- A pair is kept at **90 %** or more. It goes in `raw_registry.inclusion_dependency`, with the score and the number
  of values checked.
- After a dataset's profile is written, in the same transaction:
  - its columns are checked against every key of the tenant. Its own keys count too, for self-references such as an
    employee's manager ID;
  - its keys are checked against every other dataset's columns.
- A transaction-level advisory lock serialises this step within the tenant, so two datasets profiled at the same
  moment still meet.
- Filters are read one at a time. A column with more distinct values than the key could hold is not checked.

### 3. Not every containment is a reference
- Whole numbers from 1 to 50 sit inside any key that numbers its rows.
  - A key is *dense* when its values fill at least 90 % of the range from its minimum to its maximum (1, 2, 3 ...).
  - A whole-number column is linked to a dense key only if the two headers share a word beyond the identifier words.
  - So "Member No" links to "Member ID", and "Branch No" doesn't.
- Codes are compared in upper case: `c001` in an order file finds `C001` in the customer list.

### 4. What reads them
- data-api `GET /v1/datasets/{id}/profile` adds `links`, up to 50, each with the other dataset's name, the other
  column's header and the score:
  - `references`: this dataset's columns found in other keys;
  - `referenced_by`: other columns found in this dataset's keys.
- D-02 lists them under the keys, each linking to the other dataset: "Cust Code → Customers · Customer Code (100 %)".
- Proposals (P2-T6b) use them for child mappings and lookups.

## Consequences
- **Cost on the build server** (two cores), a million rows:
  - about 2.3 s per key filter (MD5 1 s, the bits 1.2 s);
  - about 0.3 s per sampled column.
  - ADR-0053's realistic invoice table (two keys, five other signed columns) takes 6.5 s more, its mixed table
    1.7 s more.
- Datasets profiled before this change have no signatures and are never linked: profiles run once (ADR-0021).
- A dataset profiled from its first rows (above `wheels.profile_full_scan_rows`) has filters of those rows only.
  Columns of other datasets may then look less contained in its keys than they are.
- A tenant with many large keys reads all their filters after each profile (1.2 MB per million keys).

## Alternatives considered
- **Exact containment**: keep every distinct value of every key in a table and join. Exact, but a million-row key
  costs a million rows in the tenant database, per dataset.
- **Samples on both sides (coordinated bottom-k)**: small, but a few hundred order codes checked against a
  ten-million-row key share almost no sampled hash range. The estimate is noise exactly where foreign keys are common.
- **Read the other datasets again**: exact and simple, but a download and a scan of every dataset of the tenant per
  profile.
- **Build filters with numpy**: about a second faster per million keys, at the price of a new dependency for the
  control worker.
