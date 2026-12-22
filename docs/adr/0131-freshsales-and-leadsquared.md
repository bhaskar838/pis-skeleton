# ADR-0131: Freshsales and LeadSquared, a stream read through a lookup, and records sent as attribute lists
- Status: Accepted (P4-T7d). Builds on ADR-0116 (the Connector SDK), ADR-0124 (a search API), ADR-0130 (an account's
  own address). Amends ADR-0116 §5 (§1 below)
- Date: 2026-12-22
- Spec references: §5.4 (connectors), §6.4 (mapping templates), R7 (no model where a template knows the data), §14.2
  (CI never calls a vendor); Phase 4 plan D3, D9, P4-Q2

## Context
Freshsales (Freshworks CRM) and LeadSquared are two CRMs Indian small businesses run their sales in, each signed in
with keys the owner copies from its settings, each at an address of the owner's account:

* **Freshsales** answers at the account's bundle alias (`<account>.myfreshworks.com/crm/sales`) with the user's API
  key (`Authorization: Token token=<key>`). Contacts, accounts and deals are listed only through a list view, whose
  ID differs per account and comes from `GET /api/<entity>/filters`. The reference names no filter by last change for
  lists, and limits an account to 1,000 requests an hour.
* **LeadSquared** answers at its region's API host (seven hosts, from Singapore to Canada) with an access and a
  secret key, in headers. Leads and activities changed in a range come from `POST` endpoints whose body carries the
  range (`FromDate`, `ToDate`, UTC, `YYYY-MM-DD HH:MM:SS`), the order and the page number; a lead comes as a list of
  `{Attribute, Value}` pairs.

## Decision

### 1. The SDK (`dcs_connector_sdk.rest`)
* `RestConnector.stream_for(cfg, name)`: how a stream is read this time, `STREAMS[name]` unless the connector asks
  the vendor first (Freshsales: the list view's ID, written into the path). Its failures end the stream as a page's
  do (one error mapping, `_errors`, for both).
* `RestStream.transform`: each record as DCS keeps it, made from the record the vendor sent before the cursor reads it
  (LeadSquared's attribute pairs become one object). It raises `ValueError` for a record it cannot read
  (`vendor_error`). Landing keeps the page as received, so Bronze can be rebuilt from it.
* `RestConnector.call(cfg, method, path)`: one request beside a stream's pages (a lookup, a Bulk API job), to
  `base_for`'s address, signed in, an error status raised by its reason. Salesforce's Bulk API path (ADR-0130 §5)
  uses it.

### 2. Freshsales (`connectors/freshsales`)
The owner types the bundle alias (checked: a host under `myfreshworks.com` or `freshworks.com`; `base_for` refuses
any other) and the API key. Contacts, accounts and deals are read through the view Freshsales names `All Contacts`,
`All Accounts` and `All Deals` (an account without exactly one fails the stream, `not_found`); sales activities are
one list. Pages are numbered from 1 until an empty one. With no filter by last change, every stream is read whole on
every sync (no cursor); the loader keeps one row per record, and a small business's CRM fits Freshsales' hourly limit.
A check reads the contacts' list views. Tasks and appointments (lists that must be asked by status), the selectors
(owners, pipelines, stages: shapes the reference does not show) and products (no list endpoint in the reference) are
a later version's.

### 3. LeadSquared (`connectors/leadsquared`)
The owner picks the API host from LeadSquared's list (`api_host`; `base_for` refuses any other) and types both keys,
which go in the `x-LSQ-AccessKey` and `x-LSQ-SecretKey` headers, never the query string. Leads and activities are
read by last change: the range from the cursor (`ModifiedOn`; from 2000 on a first sync) to the sync's start, oldest
change first, by page number in the body (`Paging.PageIndex`, dlt's `page_body_path`) until an empty page; a lead
names the columns its template reads (`Include_CSV`). Users are one answer, read whole. A check reads the users.
Opportunities (an administrator's advanced search, with no range) and tasks (asked owner by owner) are a later
version's.

### 4. Templates (`dcs_cbm/templates/{freshsales,leadsquared}.py`)
A template per stream. Freshsales' stages, pipelines, activity types and industries are IDs of the account's own
settings: they stay in `attributes`, with a deal's status (no stage name to read it from) and a sales activity's kind
(`other`). LeadSquared's default stages map to a lead's status; a user is active when `StatusCode` is 0. Child tables
(a Freshsales contact's e-mails, a LeadSquared activity's `Data` and `Fields`) are left to the rules.

## Consequences
* Every Freshsales sync costs one request per 25 records of each stream; an account past a few thousand records
  needs the next version's filtered search, when Freshworks documents a filter by last change.
* A LeadSquared account in a region whose host this release does not list cannot be connected until a release adds
  it; LeadSquared's 401 names the right host, which the check reports as `unauthorized`.
* The cassettes are synthetic (P4-Q2): recorded ones replace them when DCS has test accounts.
