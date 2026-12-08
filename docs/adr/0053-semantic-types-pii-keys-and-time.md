# ADR-0053: Semantic types, the PII class, candidate keys and time in the profile
- Status: Accepted (P2-T1b1)
- Date: 2026-12-09
- Spec references: §6.2 (semantic type, PII classification, keys, temporal), §8.6 (masking from the PII class), §6.3
  (the CBM's semantic vocabulary); plan D6 (no cell value in a prompt before masking); ADR-0021 (the DuckDB sandbox),
  ADR-0052 (full profiling, two passes)

## Context
§6.2 asks the profile for four more things than ADR-0052 gives:
- each column's **semantic type** (email, phone, GSTIN, PAN, IFSC, PIN, URL, IP, UUID, SKU-like, invoice-no-like,
  currency code, status or enum, free text, person name, address, ...);
- a **PII class**, `NONE`, `PII` or `SENSITIVE_PII`, which decides masking before any prompt (§8.6, P2-T3b);
- **candidate keys**: single columns with at least 99.9 % distinct values, and combinations of up to three;
- **time**: event-time and update-time columns, the history span and its granularity.

§6.2 also asks for inclusion dependencies across a tenant's datasets. Those compare datasets with each other, so they
need state outside one profile; they are P2-T1b2.

## Decision
### 1. Semantic types: value detectors, then the header, then the profile itself
`control_api.semantics` holds the rules. For integer and text columns, in this order:

1. **Value detectors** are SQL predicates over the trimmed value. The first detector, in order, that at least 90 % of
   the values pass names the column (`by: "values"`, with its share). Mostly RE2 patterns, with the identifier's
   checksum where it has one:

   | Semantic | Rule | PII class |
   |---|---|---|
   | `gstin` | 15 characters, state code, PAN, entity, `Z`, check character (base-36 weighted sum) | pii: a proprietor's GSTIN carries their PAN |
   | `pan` | `AAAPA9999A`, the fourth letter one of the holder types | sensitive_pii |
   | `ifsc` | four letters, `0`, six letters or digits | none |
   | `uuid` | 8-4-4-4-12 hex, braces allowed | none |
   | `email` | the DSL's own `EMAIL` pattern | pii |
   | `url` | `http(s)://` or `www.` | none |
   | `ip_address` | IPv4, IPv6 (full or with `::`) | pii: an online identifier |
   | `currency_code` | ISO 4217 (2025), upper case as written | none |
   | `aadhaar` | twelve digits (spaces or hyphens in fours), first 2-9, Verhoeff check digit | sensitive_pii |
   | `bank_account` | 9 to 18 digits, **only under an account header** | sensitive_pii |
   | `pin_code` | six digits, first not 0, **only under a PIN or postal header** | none |
   | `phone` | E.164 or 00-international; an Indian mobile with +91, 91 or 0; a national number after a trunk 0 | pii |
   | `invoice_no` | `INV`, `BILL`, `RCPT`, `VCH` and a number; or any code **under an invoice, bill, voucher or order header** | none |
   | `sku` | a code (letters and digits in groups, at least one digit) **under an item, SKU or part header** | none |

   Shapes that many other columns share (six digits, long digit runs, codes) count only when the header names them.
2. **Header hints**, from the column's name as the file had it, matched as whole consecutive words (*pan* is not in
   *company*; camelCase is split): health terms, bank account, identity documents (Aadhaar, PAN, passport, voter ID,
   driving licence, SSN), date of birth, postal address (not *e-mail address* or *IP address*), person name (not
   with *company*, *product*, *branch* and similar words). A hint names the column only when no value detector did
   (`by: "header"`). It always raises the PII class to its own, and never lowers it.
3. **From the profile**: `enum` when the top values cover every value, there are at most 20 and each appears at least
   twice on average; `free_text` when values average at least 30 characters and at least half are distinct.

Health terms are found by header only: no value pattern tells a diagnosis from other text. Company, city, state and
country names are not value detectors either. Their headers are the field dictionary's matter (classification,
P2-T4), and lists of places would be too long to be precise. Keys are the "ID/key" type (§3).

### 2. The PII class: the strictest finding, stricter when unsure
- The class is the strictest of: the value detector's class, the header hint's class, `pii` for free text (it may
  name people), and `pii` when at least 1 % of a text column's values **contain** an e-mail address or a phone number.
- `stats.pii = {class, because}`. The reason names a rule (`values: pan`, `header: person_name`, `free text may name
  people`), never a value.
- The profile document counts columns per class (`pii: {none, pii, sensitive_pii}`).
- P2-T3b masks from it: `pii` values reach a prompt only as format-preserving tokens, `sensitive_pii` values not at
  all.

### 3. Candidate keys
- **Single columns** are identifiers: integer or text, average length at most 64. Pass 2 counts a column's distinct
  values exactly when its HyperLogLog estimate is at least 85 % of the rows read; a column is a key when that count
  is at least 99.9 % (§6.2). DuckDB's estimate is off by up to about 7 % either way (measured from 100 to a million
  values), so a tighter screen would miss keys. A unique date or timestamp is a coincidence, not a key.
- **Combinations** are searched only when no single column is a key:
  - among the eight most varied columns that are integer, text, date or datetime, with blanks in at most 0.1 % of
    rows and average length at most 64. A date or timestamp nearly unique alone (estimate at least 85 %) is left
    out: with it, any pair would be unique by coincidence;
  - pairs first; triples only when no pair is a key, because the smallest keys are the useful ones;
  - each size gets an estimate of every combination (`approx_count_distinct(hash(...))`) and an exact count of the
    five best.
- At most five keys, ordered by size, uniqueness, then column order; columns within a key in column order.
- `profile.keys = [{columns, uniqueness}]`, over the rows read.

### 4. Time
- Dates and timestamps get their `first`, `last` and `granularity` (the finest unit any value uses: second, minute,
  hour, day, month or year) in pass 2.
- A column's role comes from its header: `updated` (*updated*, *modified*, *last changed* ...), `created` (*created*,
  *added*, *registered* ...), otherwise `event`. Dates of birth are not event times.
- The event time is the event column with the fewest blanks, else the created one. Its first and last values are the
  history span (`span_days`).
- `profile.temporal = {columns, event_time, update_time, first, last, span_days, granularity}`, or none without dates.

### 5. Cost: detectors are screened on the sample
- Each detector costs about a second per ten columns and million rows on the build server. Thirteen of them on
  every integer and text column made pass 2 twice as long.
- So a detector is counted over all rows only when a value of the first 10,000 rows (ADR-0021's sample) passes it, or
  when the sample has no value. Most columns keep none.
- The cost of that: a column whose first 10,000 values all fail a detector, and whose later values pass it 90 % of the
  time, gets no semantic type from values.
- The search for e-mail addresses and phone numbers inside text is not screened: it is the privacy check, and its 1 %
  threshold could hide behind a clean sample.
- Measured on the build server (two DuckDB threads), a million rows × 20 columns:
  - ADR-0052's mixed set takes 35 s for the columns (33 s before) plus 3.5 s for keys (a worst case: no single key,
    and random numbers make pairs unique).
  - A realistic invoice table with names, e-mail addresses, phones, PAN, GSTIN and dates takes 28 s, keys included.
- The panel setting `wheels.profile_full_scan_rows` says about 40 seconds.

### 6. Version, API, D-02
- `profiler_version` becomes `full-2`. Profiles already written keep their version and have no keys or time.
- data-api `GET /v1/datasets/{id}/profile` adds `keys` and `temporal`; a column's `stats` carry `semantic` and `pii`.
- D-02 shows the semantic type under the column's type, a "Personal data" or "Sensitive" badge under its name, and
  above the table the key(s) and the history span ("1 Jan 2024 – 12 Jan 2024, daily, by Joined"), in the file's own
  headers.
- The mapping's prompts still carry no values, and no semantic type yet. P2-T4 adds what classification needs.

## Consequences
- Masking (P2-T3b) and classification (P2-T4) read `stats.pii` and `stats.semantic`. Proposals and dry runs (P2-T6b,
  P2-T7) read the keys. The DRP's history span (P2-T12) starts from `temporal`.
- **Headers are metadata, but they decide PII.** A column named "Customer Name" is `pii` whatever it holds. A column
  of names under a header the hints do not know is `none` unless its values are free text. P2-T15's suite checks that
  no raw PII reaches a logged prompt, whatever the class says.
- Keys are found over the rows read. A dataset profiled from its first rows (above the panel limit) may have keys
  that the full dataset does not keep.

## Alternatives considered
- **Count every detector over every row:** simpler, and no sample blind spot, but pass 2 took twice as long.
- **A named-entity model for person names (spaCy, Presidio):** a model on the data path, heavy for a profile, and
  still guessing on Indian names. Headers say it more cheaply; free text stays `pii` either way.
- **Keys from the sample:** fast, but a sample of 10,000 rows calls many columns unique that are not.
- **Exact distinct counts of every pair:** 28 hash aggregates over every row for eight columns; the estimate screens
  them first.
- **Keep searching triples after a pair is found:** more alternatives, about as long again, and a triple that holds
  next to a pair key is rarely the key a person means.
