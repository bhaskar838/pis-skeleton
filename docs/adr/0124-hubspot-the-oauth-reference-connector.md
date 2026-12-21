# ADR-0124: HubSpot, the OAuth reference connector, and reading a search API
- Status: Accepted (P4-T7b). Builds on ADR-0067 (mapping templates), ADR-0116 (the Connector SDK), ADR-0119
  (Razorpay, its templates, a table's dataset named after it), ADR-0122 (the OAuth broker), ADR-0123 (the token
  lifecycle). Amends ADR-0116 §5 (§2 below)
- Date: 2026-12-20
- Spec references: §5.4 (connectors: incremental cursors, rate limits), §6.4 (mapping templates), R7 (no model
  where a template knows the data), §14.2 (CI never calls a vendor); Phase 4 plan D3, D9, P4-Q1, P4-Q2

## Context
HubSpot is the OAuth reference connector: the CRM a small business runs its sales and support in, signed in through
DCS's app (ADR-0122) and kept signed in by its `TokenWorkflow` (ADR-0123). Its incremental read is the CRM search,
`POST /crm/v3/objects/<object>/search`: a JSON body that filters and sorts by the last-modified property and carries
the next page's `after`. The list endpoints filter by nothing. The search pages no further than 10,000 results.

The Connector SDK read only with `GET` and query parameters, and a cassette, like the vendor simulator, told
requests apart by method, path and query: every search page is the same `POST` to the same path, so a replay would
answer the first page forever.

## Decision

### 1. The SDK reads a search API (`dcs_connector_sdk.rest`)
A `RestStream` may say `method="POST"` and `body`: a function of the stream's formatted start (`None` when it reads
from the beginning) and end that returns the JSON body. dlt's paginator puts the next page's cursor into the body
(`cursor_body_path`). `max_pages` stops a read after that many pages when the vendor has more: the read ends with an
`info` log `page_cap_reached` and the stream's state, so the next sync goes on from the cursor. It is only safe when
the records come oldest change first, which a capped stream must ask for.

### 2. A cassette may name the body it answers (`dcs_connector_sdk.cassette`, `simulator`)
An interaction's request may hold `json`, the JSON body it answers; it matches a request whose body is that JSON,
whatever the order of its keys (both sides are compared as canonical JSON: sorted keys, no spaces). An interaction
without `json` matches any body, so every cassette written before stays as it was. `ReplayAdapter.bodies` records
each call's body beside `calls`. The vendor simulator matches bodies the same way, so it serves HubSpot's search.

### 3. The connector (`connectors/hubspot`)
A workspace package, `dcs-connector-hubspot` 1.0.0, under the `dcs.connectors` entry points: the acquire worker's
image now ships two connectors. Its `spec.json`:
- **Auth**: `oauth2`, provider `hubspot`; the access token as a bearer token. The check reads the account's details
  (`GET /account-info/v3/details`), which any token may read whatever streams it was granted.
- **Settings**: none. A CRM's whole history matters: every stream reads from the beginning on its first sync.
- **Streams** (13, each keyed by `id`): contacts, companies, deals, deal pipelines, owners, products, line items,
  tickets, and the engagements HubSpot's v3 API splits into calls, e-mails, meetings, notes and tasks. Products and
  line items need HubSpot's `e-commerce` permission and are not chosen by default. `oauth_providers/hubspot.yaml`
  names each stream's scopes (the engagements read with the contacts scope, as HubSpot's reference says).
- **Rate limit**: 4 requests a second for each credential, under the search API's 5 a second for each account.

Each searched stream names the properties it reads, and only those its template reads (§5) or a reviewer may want;
never a message's content (an e-mail's or note's body, a call's recording or notes). Every property comes back as
text and is kept as written.

### 4. Increments by the last change
A searched stream filters `GTE` on its object's last-modified property (`lastmodifieddate` for contacts,
`hs_lastmodifieddate` for the rest) in epoch milliseconds, sorts by it ascending, 200 a page, and stops after 50
pages, the 10,000 results HubSpot allows. Its cursor is the record's `updatedAt`, the same instant, kept as the SDK
keeps every cursor: from the cursor inclusive, the records at it as hashed keys so none is read twice (ADR-0116 §4).
A full refresh searches from the beginning. Owners (`GET /crm/v3/owners`, paged by `after`) and the deal pipelines
with their stages (`GET /crm/v3/pipelines/deals`, one answer) are read whole on every sync.

Two limits, both HubSpot's search: a record not yet read whose place moves while a sync reads (another record
changed under it) can be passed over until the stream's next full refresh; and more than 10,000 records changed at
one instant (a bulk import) hold the stream at that instant, each sync logging `page_cap_reached`, until a person
refreshes it in smaller pieces. A tie-break by ID would lift the second and waits for a real account to test it
against (P4-Q1).

### 5. Templates (`dcs_cbm/templates/hubspot.py`)
A template per stream the CBM has a place for, bound to the parser `hubspot` and its stream, reading Bronze's
`properties.<name>` columns: contacts as `person`, companies as `party` (a business, or a vendor), deals as
`opportunity`, pipelines as `pipeline`, owners as `employee` (pseudonymised, ADR-0069), products as `product`,
tickets as `ticket`, and the five engagements as `activity` of their kind. Times are read as ISO 8601; a deal's
amount is in its own currency, else the books' (HubSpot's account currency, which DCS takes to be the
organisation's); HubSpot's enumerations map to the CBM's words, `other` when HubSpot documents more. A deal's
`won_at` and `lost_at` are left out: a value for only some rows reads to the dry run as a close date that does not
parse, and its status and expected close already say it. Links (an owner, a deal's pipeline and stage) stay in
`attributes` with HubSpot's IDs. Line items and the child tables (a pipeline's stages, an owner's teams) have no
template: the rules and a reviewer map them.

`tests/connector_templates/test_hubspot.py` maps every cassette through Bronze, the profiler, the template and the
dry run; each templated table is accepted without review and loads, its rows pinned in `hubspot.golden.json`.

## Consequences
- A HubSpot source signs in, syncs and maps itself with no model and no person, on synthetic cassettes from
  HubSpot's reference until DCS's app and a test account exist (P4-Q1, P4-Q2); the vendor simulator serves them.
- Any vendor whose increments are a search can now be read; the next ones (Salesforce's SOQL, Zoho's COQL, P4-T7c)
  build on the same three fields of `RestStream`.
- A search's page cap is visible in a run's log and nowhere silent; the two limits of §4 are written down here and
  in the connector, not hidden.
