# ADR-0067: Mapping templates
- Status: Accepted (P2-T10). Extends ADR-0049 (mapping proposals); extended by ADR-0163 (Tally's masters, `tally_ledger_entries@3`, `Template.when`)
- Date: 2026-12-10
- Spec references: §6.4 (templates before the model), §17.2 (Mapping Spec provenance `template:<name>@<version>`);
  Phase 2 plan P2-T10; ADR-0026 (Tally exports), ADR-0062 (dry runs), ADR-0066 (rule proposals)

## Context
Many small businesses send the same few exports: Tally's day book, a billing tool's invoice register, a customer
list. The mapping worker guessed each of them afresh: the classifier chose an entity from the headers, and the model
broke its ties. That costs a model call per dataset, and a guess can be wrong where nothing needs guessing. Tally's
day book is the clearest case. Its columns are always the same, and Tally writes a ledger line's debit as a negative
amount with a flag, which no rule reads.

A template is a mapping written in advance for an export we know.

## Decision
### 1. The format (`dcs_cbm/templates/`)
A template lives in the CBM package, as Python, beside the entities it maps to. Each one has:
- a name and a version (`tally_vouchers@1`). A released template never changes: a new mapping is a new version, so a
  spec's provenance `template:<name>@<version>` always says what wrote it;
- **roles**: the columns it knows, each with the headers that fill it. Some roles are required;
- **fields**: which CBM field each role fills, per entity (the target, then its children). A field's value is a role,
  read as the rule draft reads a column it matched: the profiled date format, the organisation's locale, the books'
  currency (ADR-0066). Or it is a Transform DSL expression the template writes over `col("<role>")`, with `$currency`
  standing for the books' currency;
- **key**: the roles that may be the source key, in order;
- optional **parser** (`tally`) and **stream** (`vouchers`) that the dataset must come from;
- **min_roles**, **refuses** (headers that rule the template out) and **row filters**.

A test checks that every template fits the CBM: each field exists and is neither a reference nor a secret, each
expression reads only the template's roles and type-checks for its field, the target's required fields read required
roles, and every header is normalised.

### 2. Matching
- **Headers** are normalised before they are compared: words are split where a lower-case letter meets a capital,
  case is folded, and every run of other characters than letters, marks and digits becomes one space. So
  `Invoice No.`, `invoice_no` and `InvoiceNo` are all `invoice no`, and Tally's `@action` is `action`. Marks are kept
  so that Devanagari headers stay whole. A header matches exactly, never as a part: `Due Date` is not `date`. Both
  the Bronze name and the file's header count, when Bronze renamed a column.
- Each column fills at most one role. A template matches when it has every required role, at least `min_roles` in
  all, and none of its refused headers.
- **The key must be unique.** The first key role that the profile found filled and unique is the source key. A
  template with key roles does not match a dataset where none is unique. A register that repeats its invoice number
  has a row per item, and the rules map it better, with its lines.
- **Which template**: one bound to a parser and a stream comes before a generic one. Then the one with the most roles
  wins.
- The parser family comes from the registry (`schema_snapshot ->> 'parser'`, `tally/1` → `tally`): `Dataset.parser`.

### 3. The proposal (`mapping_worker/templated.py`)
- The proposer is `template:<name>@<version>`. The first note names the template.
- Every part is 0.95 sure (`TEMPLATE`), which is above τ_auto's default of 90 %. A field read from a role is at most
  as sure as the column's profile lets it be: a date that reads day-first and month-first alike stays at 0.7, as in
  the rule draft. A column whose profiled type cannot fill its field is left out, with a note.
- So a template's spec is accepted without review when its columns hold what it expects, its key is unique and the
  dry run (ADR-0062) finds nothing.
- A child is created only when the dataset has a role that the child reads and the target does not. Its required
  fields must also be filled. A customer list with only a country gets no address.
- The row filters are the template's, for the roles the dataset has, followed by the rules' subtotal filters.
- When the template cannot fill its target's required fields from the dataset's columns, there is no template
  proposal. The rules and the model map the dataset as before.

### 4. In the worker
`map_dataset` tries the templates before anything else, before the unpivot (ADR-0066 §5) and the classifier. A
dataset that a template knows gets the template's version. The classifier, Mapping Memory and the model are not
asked, so it costs no model call. A template's version goes through the same contract check, dry run and τ_auto
decision as any other. The benchmark replays the templates too (P2-T4c).

### 5. The first templates
| Template | Matches | Maps to |
|---|---|---|
| `tally_vouchers@1` | parser `tally`, stream `vouchers`: GUID, date, voucher type | `journal_entry`, keyed by the GUID; `parse_date(date, "%Y%m%d")`; vouchers marked deleted (`@action`), cancelled or optional are left out |
| `tally_ledger_entries@2` | parser `tally`, stream `vouchers / ledger entries` | `journal_line`: the amount without its sign is the debit when `ISDEEMEDPOSITIVE` is Yes, else the credit, and the other side is 0 (version 1 left it empty, which the dry run quarantines: ADR-0081); in the books' currency; keyed by the rules (a hash: nothing tells a voucher's lines apart, so a person checks it) |
| `invoice_register@1` | invoice number (unique), date, total and one more role; no payment or item columns | `invoice` |
| `customer_list@1` | a customer, client, company or party name, and two more roles; no order, invoice or amount columns | `party`, with an `address` and a GSTIN `identifier` when the list has them; keyed by the customer code, else by the name, which must then be unique |

The plan named the Tally day book "→ invoice, payment". A dataset has one live spec (ADR-0044), and the spec's row
filters cover all its entities. So a voucher stream cannot become invoices for its Sales vouchers and payments for
its Receipts. Vouchers become journal entries, as the corpus labels them. Deriving invoices and payments from them is
P2-Q9.

## Consequences
- Tally day books, and invoice registers and customer lists with common headers, are mapped without a model call.
  Where their columns hold what the template expects, they are accepted without review.
- References to other streams stay unfilled: a voucher's party, a line's voucher and ledger, an invoice's customer.
  Their names stay in `attributes`. Linking them is entity resolution and the graph (P7). Until then a Tally journal
  line carries its amounts and its ledger's name, but no link to its voucher.
- A template that matches by headers can still be wrong for an odd file. Its guards are the unique key, the refused
  headers, the type fit of each column and the dry run. The benchmark checks that no template accepts a wrong target.
- New exports become new templates in `dcs_cbm/templates/`, with a test each.

## Alternatives considered
- **Templates as data (YAML) in the Control DB, editable by staff.** Rejected for now: a template is code that must
  type-check against the CBM and pass the benchmark. Staff-authored templates could come with the template UI later.
- **Templates as Mapping Spec documents with the column names filled in.** Rejected: dates, amounts and phones
  depend on the profile and the organisation's locale, which the rule draft already reads. A template names fields,
  and the rules write their expressions.
- **Matching headers by similarity (embeddings) instead of exact normalised headers.** Rejected: a template is meant
  to be sure. Near matches are the classifier's and Mapping Memory's work.
- **Vouchers to invoices and payments by voucher type (the plan's wording).** Needs a row filter per entity or one
  spec per entity. See P2-Q9.
