# ADR-0130: An account's own API address, regional sign-in, and the Salesforce, Zoho CRM and Pipedrive connectors
- Status: Accepted (P4-T7c). Builds on ADR-0116 (the Connector SDK), ADR-0117 (the acquire worker and its egress
  guard), ADR-0122 (the OAuth broker), ADR-0123 (the token lifecycle), ADR-0124 (HubSpot, a search API), ADR-0128
  (the catalog). Amends ADR-0116 §5 and ADR-0122 §3 (§1 to §3 below)
- Amended by ADR-0133 §1: a kept value may come from the sign-in's callback (QuickBooks' `realmId`)
- Date: 2026-12-22
- Spec references: §5.4 (connectors), §5.5 (the OAuth broker), §6.4 (mapping templates), §8.8 (egress), R7 (no model
  where a template knows the data), §14.2 (CI never calls a vendor); Phase 4 plan D3, D9, P4-Q2

## Context
HubSpot answers every account at one address. The next three CRMs do not:

* **Salesforce** answers each org at its own address, which the token answer names in `instance_url`
  (`https://<my-domain>.my.salesforce.com`); the answer has no `expires_in`.
* **Zoho** keeps each account in one data centre (US, EU, India, Australia, Japan, China, Canada). The sign-in page
  is one for all, but its callback names the account's accounts server (`accounts-server`), where the code must be
  exchanged and every refresh sent (Zoho refuses a token call at another), and the token answer names the account's
  API address (`api_domain`, `https://www.zohoapis.<region>`).
* **Pipedrive** answers each company at `https://<company>.pipedrive.com`: OAuth's token answer names it
  (`api_domain`); with a personal API token, the owner says which company.

So the address a source's requests go to comes from the vendor at sign-in, and the egress guard (ADR-0117), which
allowed a connector's fixed `BASE_URL`, must allow that address and nothing else. An address from a token answer is
the vendor's word over TLS; DCS still never sends a token to an address that is not the vendor's.

## Decision

### 1. A provider keeps named fields of the token answer (`oauth_providers/*.yaml`, `dcs_connector_sdk.oauth`)
A provider file may say `keep`: fields of the token answer kept with the tokens (at most four, never a token field's
name), each with a `pattern` that every value must fit whole (an `https://` address, anchored) and the `example`
the vendor simulator answers. `token_set` keeps each one: a code's answer must hold it and fit; a refresh's may leave
it out, and the earlier value stays. One that does not fit is refused like any unusable answer (`vendor_error`), and
the earlier tokens stay. The kept fields go into the `oauth_token` credential under their own names, sealed with the
tenant's key like the tokens (ADR-0122 §4); no route returns them.

Salesforce keeps `instance_url` (on `salesforce.com` or `force.com`), Zoho and Pipedrive `api_domain` (on
`zohoapis.<region>` and `<company>.pipedrive.com`).

### 2. A regional provider's server (`regional`, the callback, the exchange, refresh)
A provider file may say `regional`: the callback's parameter that names the account's server, and the servers there
are (https origins, the token endpoint's own among them). The web app's callback passes Zoho's `accounts-server` on
as `server`; control-api's callback refuses a server the provider does not list (`oauth-code-invalid`, audited as
`server_invalid`), before the code reaches the acquire worker, and passes a listed one in `ExchangeCodeInput.server`
(a new field, empty for every other provider). The acquire worker checks it again, exchanges the code at that
server's token endpoint (`Provider.token_url_for`: the same path on the account's server) behind the egress guard
(that one host), and keeps the server with the tokens (`token_server`); `acquire.refresh_token` sends every refresh
there. A stored server this release no longer lists ends refreshing (`refresh_refused`): only a new sign-in mends
it. The vendor simulator is every provider's one server: `simulated` drops `regional`, and its token answers hold
each kept field's `example`.

### 3. The connector's address (`RestConnector.base_for`, `BASE_FROM`, the egress guard)
`base_for(spec, cfg)` says where a source's requests go: the simulator's address when the deployment sets one
(ADR-0122 §8); else, for a connector that names a kept field in `BASE_FROM` and an OAuth source, that field of the
credential, checked again against its provider's pattern; else `BASE_URL`. A connector whose address is a setting
overrides it and refuses a value it does not reach (Pipedrive's `company_domain`, a host label). A missing or
unfitting address is a settings error (`/credentials/<field>: the sign-in's address`, or `/settings: the address`):
the check and the read ask nothing. The egress guard's `policy_for` allows `base_for`'s host beside the connector's
own hosts, and no host when the address does not fit.

### 4. Reading what the three APIs need (`dcs_connector_sdk.rest`)
* `RestStream.query` and `request_headers`: query parameters and headers built from the stream's formatted start
  and end, like a search's body (ADR-0124 §1), for a filter that is not a parameter of its own: Salesforce's SOQL
  (`q`, a `WHERE` only when there is a start) and Zoho's `If-Modified-Since`. Both go with every page.
* A stream's `paginator` may be a class, made afresh for each read: Salesforce's `NextRecords` resolves
  `nextRecordsUrl` (a path from the API's root) against the address the query went to, so the simulator's prefix
  stays, and refuses a next page outside the query resource.
* An answer without content (`204`, `304`) ends the stream with its cursor kept: Zoho does not document what it
  answers when nothing changed since `If-Modified-Since`.
* `closing_events`: how a stream's read ends (what its cursor dropped, then its checkpoint), for a connector that
  reads a stream its own way.

### 5. The connectors (`connectors/salesforce`, `connectors/zoho_crm`, `connectors/pipedrive`)
Each reads its CRM's standard records, names the fields its templates read and no more (never a description, a
note or a message body), reads the whole history (no start date), and ships synthetic cassettes, one per stream and
the check, each naming the vendor's reference it follows (P4-Q2: recorded when DCS's apps exist).

* **Salesforce** (OAuth with PKCE; API v68.0): accounts, contacts, leads, opportunities, products, users and cases by
  the REST query, oldest change first by `SystemModstamp` (the cursor), from the cursor to the second. Tasks and
  events, an org's biggest objects, by the **Bulk API 2.0**: a query job (no `ORDER BY`, which would stop Salesforce
  splitting it), polled every five seconds for at most an hour (`Failed`, `Aborted` or too slow: the stream fails),
  then its CSV result sets, 50,000 records each, by `Sforce-Locator` until `null`. Every CSV value is text and an
  empty field a null, so Bronze holds the columns a REST read gives. The org's edition must allow the API
  (Enterprise, Unlimited, Performance, Developer; Professional with the add-on): the catalog's
  `plan_requirements` says so, and an org without it answers `API_DISABLED_FOR_ORG`, a `forbidden` check. The
  check reads `/limits`. A refresh token stays the same unless the org turns on rotation, and a rotating answer
  carries the new one, so the provider is `static`; with no `expires_in`, an access token is taken to last two hours
  (the default session timeout), and a probe refused earlier forces a refresh (ADR-0123).
* **Zoho CRM** (OAuth, `Authorization: Zoho-oauthtoken`): leads, contacts, accounts, deals, products, tasks, calls
  and events by module, 200 a page, sorted by `Modified_Time` (the cursor) from `If-Modified-Since`, the next page
  by `page_token` (which goes past page numbers' 2,000 records); the users read whole, page by page until
  `more_records` is false. The scopes are per module (`ZohoCRM.modules.<module>.READ`), comma-separated, with
  `access_type=offline` for a refresh token that never expires.
* **Pipedrive** (OAuth, or a personal API token in `x-api-token` with the company's domain): API v2's deals,
  people, organizations and activities sorted by `update_time` (the cursor) from `updated_since`, 500 a page by
  `cursor`; products, pipelines and stages read whole; the users from v1 (one answer). Scopes are the app's, set in
  Pipedrive's Developer Hub, not asked for at sign-in.

### 6. Templates (`dcs_cbm/templates/{salesforce,zoho_crm,pipedrive}.py`)
A template per stream the CBM has a place for, bound to its connector and stream: Salesforce and Zoho CRM every
stream, Pipedrive every stream but the child tables Bronze makes of its lists (a person's e-mails and phones, a
product's prices, a user's access), which the rules and the reviewer map. Default picklist values map to the CBM's
words, an added one to `other`; a deal is won, lost or open by its stage or flags. Money is in the books' currency
unless the record names its own (Pipedrive's `currency`). Probabilities are percentages and the CBM's a fraction:
the DSL does no arithmetic, so they stay in `attributes`, as do owners and links to records a spec does not create.
Phones are the plain `Phone` column, which the transform writes as E.164. `tests/connector_templates` maps each
connector's cassettes through Bronze, the profiler, the template and the dry run against golden rows
(`golden.py`, shared).

Left for later versions, each a new connector version: custom fields and custom objects; deleted records
(Salesforce's `queryAll`, Zoho's deleted-records API, Pipedrive's deleted deals); multi-currency orgs and accounts
(Salesforce's `CurrencyIsoCode`, Zoho's `Currency`), whose amounts are taken in the books' currency meanwhile;
Salesforce sandboxes (`test.salesforce.com`); Zoho's and Pipedrive's webhooks.

## Consequences
* An address from a vendor is used only after it fits a pattern written in this release; a vendor that moves an
  account to an address outside it is refused, visibly, until the pattern is widened in a release.
* A Zoho account signed in at one data centre never sends a token to another; a Zoho account whose callback names
  no server is exchanged at the US one, which refuses it (`code_refused`), so the owner sees the sign-in fail rather
  than a wrong region.
* The connectors' cassettes are synthetic: the field names and answers follow each vendor's reference, and a
  recorded cassette (P4-Q2) replaces each when DCS's apps exist.
