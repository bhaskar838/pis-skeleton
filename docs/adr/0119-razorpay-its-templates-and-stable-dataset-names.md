# ADR-0119: Razorpay, its templates, and a stream's datasets named alike in every batch
- Status: Accepted (P4-T7a1). Builds on ADR-0043 and ADR-0064 (the Transform DSL), ADR-0044 (a released helper
  never changes), ADR-0045 (core IDs), ADR-0062 (the dry run), ADR-0067 (mapping templates), ADR-0116 (the
  Connector SDK), ADR-0117 (the acquire worker). Amends ADR-0116 §7 and ADR-0117 §3 (§4 below). P4-T7a2 adds the
  carried specs of plan D9 (ADR-0120)
- Date: 2026-12-19
- Spec references: §5.4 (connectors), §6.4 (mapping templates), R7 (no model where a template knows the data),
  §14.2 (CI never calls a vendor); Phase 4 plan D9, P4-Q1

## Context
Razorpay is the first real connector: payments, orders, refunds, settlements, invoices, customers and subscriptions
of an Indian business. Plan D9 wants every connector's streams mapped by templates, so a sync maps itself with no
model and no person. Two things were missing. The DSL could not read Razorpay's times (Unix seconds) or say which
day in India a payment fell on. And an API batch named its datasets by their place in the batch (`t003_refunds`),
so the same stream had a different name in a batch where an earlier stream had nothing new, and core IDs, which are
made from that name (ADR-0045), would change with it: a customer read again by the next sync would become a second
customer.

## Decision

### 1. The connector (`connectors/razorpay`)
A workspace package, `dcs-connector-razorpay` 1.0.0, shipped to the acquire worker under the `dcs.connectors` entry
points (ADR-0117) and copied into the services' image without its cassettes and tests. Its `spec.json`:
- **Auth**: `api_key_pair`, the key ID (`rzp_live_…` or `rzp_test_…`) and the key secret (secret), as HTTP Basic.
  The check is `GET /v1/payments?count=1`.
- **Settings**: an optional `start_date`; a first sync reads all history otherwise.
- **Streams**: the seven above, each keyed by `id`. All but subscriptions are chosen by default. Customers have no
  cursor and are read whole; the others read from `created_at` (Unix seconds), sent as `from`. `to` is not sent:
  Razorpay lists newest first, and the SDK's inclusive cursor with hashed boundary keys already leaves out what the
  last sync read.
- **Paging**: `count=100` and `skip`, until an empty page (dlt's `OffsetPaginator` without a total).
- **Rate limit**: `Retry-After`, at most 5 requests a second per credential.

Razorpay answers a bad key with 400 and "The api key provided is invalid", not 401. The SDK gains a hook,
`RestConnector.reason_for(response)`, and Razorpay maps that answer to `unauthorized`: the check fails the same way
whether the vendor says 401 or this. The hook reads at most 64 KiB of the body and its result is a reason code,
never the vendor's words. A read whose transport failed before any answer is `vendor_error`.

The cassettes are synthetic (P4-Q1): one per stream and the check, written from Razorpay's API reference, whose page
each names, with fake keys (`scrub_errors` refuses real ones) and made-up data. Two things in them stand for what the
reference does not settle until a recording replaces them: that the invoices list takes `count`, `skip` and `from`
as the other lists do (the reference lists none of them, its errors name `from` and `to`, its SDK sample sends
`count`), and that `skip` has no ceiling a large account reaches (P4-Q9).

### 2. Two DSL functions: `from_unix` and `local_date`
- `from_unix(x)`: the timestamp `x` seconds after 1970-01-01 UTC. `x` is a number or text that reads as one;
  fractions are kept to the microsecond, rounded. A value outside the DSL's years (1900 to 9998) is null, as any
  date the DSL cannot hold is.
- `local_date(ts, "Asia/Kolkata")`: the day `ts` falls on in the zone; the zone is a literal from the DSL's list of
  time zones (the Workbench completes it from the catalog).

Both compile inline, to `to_timestamp`, `floor` and `AT TIME ZONE`, which DuckDB and Postgres read alike: no new
helper body, so no tenant migration and nothing released changes (ADR-0044). Their cases in `examples.py` run on
both engines, and the property tests generate them.

### 3. The templates (`dcs_cbm/templates/razorpay.py`)
One template per stream, version 1, bound to the parser family `razorpay` and to the stream (ADR-0067), keyed by
`id`:

| Stream | Target | What it reads |
|---|---|---|
| payments | `payment` | received, through the gateway `razorpay`; method and status mapped (a partly refunded payment is `partially_refunded`), the bank's reference (`acquirer_data.rrn`), amount, fee and the GST on the fee |
| orders | `order` | the receipt as its number, the time, status, amount |
| refunds | `refund` | the time, status, amount |
| settlements | `settlement` | the day in India, the UTR as the bank's reference, status, net amount, fees and their GST, in rupees |
| invoices | `invoice` | the number, the day issued (the day made, for a draft) and due, status, subtotal, tax, total, balance |
| customers | `party` | name, code, e-mail, phone (E.164 for India), first seen, and the GSTIN as an `identifier` |
| subscriptions | `subscription` | status, the day it started and the end of its period, quantity |

What they rely on, from the reference: amounts are integers in paise, the `_minor` fields' unit, read as written;
a payment's `fee` is what Razorpay charged, its GST included, and `tax` is that GST (so are a settlement's `fees` and
`tax`). A status the reference does not list is `other`. A day is the day in India, where a Razorpay account is.
Links between streams (a payment's order, a refund's payment, an invoice's customer) stay in `attributes` with
Razorpay's IDs: a spec writes references only to the records it creates, and entity resolution links the rest (P7).

An invoice's line items are a child table whose rows name their invoice by row number, which a spec cannot turn into
a reference to another dataset's record: they have no template and go to the rules and review. Every stream's own
table has one, so Razorpay meets D9's 90%.

`tests/connector_templates` takes each cassette the way a sync does (the connector on dlt's session, the SDK's
Bronze writer, the registry's profiler, the dataset the mapping worker reads), maps it with its template and
dry-runs the version over its rows. Every stream's version is accepted without review and loads with nothing
quarantined, and the rows core would hold are pinned in `razorpay.golden.json` (`DCS_UPDATE_GOLDEN=1` after a
change to the templates, the connector, Bronze, the profiler or the mapping step; times are written in UTC).

### 4. A stream's datasets are named alike in every batch
An API table's dataset (its Bronze directory, the manifest's `stream` and the registry's) is the table's name with
each part made safe and the dots turned into hyphens: `payments`, `invoices-line_items`. It is no longer numbered
among the batch's tables, so it does not depend on what else the batch holds. A name longer than the manifest's 128
characters is cut and ends with eight hex digits of its SHA-256; two tables of one stream whose names come out alike
(they differ only in punctuation) are told apart with `-2`, `-3`. A stream's name holds no hyphen (Connector Spec
v1), so one stream's tables never take another stream's name, and the manifest refuses two tables with one name
(the registry keeps one dataset per name and batch). Bronze keys become `bronze/<source>/payments/batch=<batch>/…`.

This amends ADR-0116 §7 (`finish` wrote the parse worker's `t001_<name>/`) and ADR-0117 §3 (tables numbered across
the batch's streams). A file's datasets keep their numbers: a file's tables are its own, the same in every upload of
it.

## Consequences
- A Razorpay sync's streams map themselves with no model; the invoices' line items wait for a person.
- A stream's core rows keep their IDs from one sync to the next.
- When the founder opens a Razorpay test account, recordings replace the cassettes and settle P4-Q9.
