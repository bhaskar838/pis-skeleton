# ADR-0133: QuickBooks Online and Xero: a company named in the callback, and the organisation found after sign-in
- Status: Accepted (P4-T7e). Builds on ADR-0116 (the Connector SDK), ADR-0122 (the OAuth broker), ADR-0130 (kept
  values, an account's own address), ADR-0131 (`stream_for`, `transform`). Amends ADR-0116 §5 and ADR-0130 §1
- Date: 2026-12-22
- Spec references: §5.4, §5.5, §6.4, R7, §14.2; Phase 4 plan D3, D9, P4-Q2

## Context
The two accounting systems small businesses outside India most often keep their books in, each signed in with
OAuth, each answering one company of the many a sign-in may reach:

* **QuickBooks Online** names the company the owner picked in the sign-in's callback (`realmId`), not in the token
  answer, and every API path holds it (`/v3/company/<realmId>/...`). Records are read by a query language whose
  paging (`STARTPOSITION`, `MAXRESULTS`) is written into the statement; a query that finds nothing leaves the entity's
  key out of its answer. Intuit's developer pages render only in a browser: the evidence is Intuit's own OpenID
  discovery document, its OAuth client and sample app, and the V3 Java SDK's data definitions and query builder.
* **Xero** reaches every organisation the owner connected: `GET /Connections` lists them, and every accounting
  request names one in the `xero-tenant-id` header. Its JSON writes instants as Microsoft JSON dates
  (`/Date(1518685950940+0000)/`). Xero's pages render only in a browser: the evidence is Xero's own OpenAPI files.

## Decision

### 1. A value kept from the callback (`oauth_providers/*.yaml`, the broker)
A provider's kept value (ADR-0130 §1) may come `from: callback`: a parameter of the sign-in's callback, checked by its
anchored pattern; a value from the token answer must still be an https address. The web app passes QuickBooks'
`realmId` on; control-api refuses a callback without a fitting value (`oauth-code-invalid`, audited as
`callback_invalid`) and passes it in `ExchangeCodeInput.callback`; the acquire worker checks it again and keeps it with
the tokens, and a refresh keeps it. The vendor simulator sends each such value's example back with the code.

### 2. The SDK (`dcs_connector_sdk`)
* A cursor may be a Microsoft JSON date (`state._datetime`): milliseconds since 1970, an instant in UTC.
* `RestStream.absent_is_empty`: an answer whose object for the records lacks their key is an empty page; a missing
  object is still a changed API.
* `RestConnector.check_request(cfg)`: where a check asks, when the path is the account's.

### 3. QuickBooks Online (`connectors/quickbooks_online`)
Every request goes to `https://quickbooks.api.intuit.com/v3/company/<realmId>` (`base_for`; a `realmId` that is not
digits is refused), with `Accept: application/json`. Customers, vendors, invoices, bills, payments, items, accounts
and credit memos are read by `select * from <Entity> where MetaData.LastUpdatedTime >= '<cursor>' orderby
MetaData.LastUpdatedTime`, then `STARTPOSITION` and `MAXRESULTS`, as the SDK's `QueryMessage` writes them; the next
page starts after the records the last one gave, until one gives none (`QueryPages`), whatever page size the API keeps
to. The cursor is `MetaData.LastUpdatedTime`. A check reads the company's information. The provider (`intuit`) takes
the app's secret as Basic auth, names no PKCE, and asks for `com.intuit.quickbooks.accounting`. The shapes of
customers, vendors and bills follow the SDK's definitions as summarised, not read whole: the synthetic cassettes are
replaced by recorded ones when DCS's app exists (P4-Q2).

### 4. Xero (`connectors/xero`)
`stream_for` reads `GET /Connections` and takes the one organisation, or the one the owner names (`organisation`)
among several; none fails the stream (`not_found`), several unnamed fail it (`invalid_settings`). Sales invoices and
bills are `Invoices` told apart by `where` (`Type=="ACCREC"`, `Type=="ACCPAY"`), sales credit notes `CreditNotes`
(`Type=="ACCRECCREDIT"`), then payments, contacts, accounts and users; pages by `page` until an empty one; changes
since the cursor by `If-Modified-Since`; the cursor is `UpdatedDateUTC`. Every record's Microsoft JSON dates are
written as ISO 8601 in UTC (`iso_dates`, a `transform`), so Bronze and the templates read instants; landing keeps the
page as received. A check lists the connections. The provider (`xero`) asks for `offline_access` and the read scopes
each stream needs; the files read do not say whether refresh tokens rotate, so the provider is `static`, which keeps a
new refresh token when one comes.

### 5. Templates, and what waits
A template per stream: QuickBooks' documents by `Balance` (zero: paid, else issued; the DSL does not compare amounts),
items by `Type`, accounts by `Classification`; Xero's documents by `Status`, payments by `PaymentType`, contacts by
`IsSupplier` and `IsCustomer`, accounts by `Class`. Lines are child tables left to the rules. Later versions: sandbox
companies, deleted records (QuickBooks' Change Data Capture), multi-currency home amounts, Xero's items, bank
transactions, journals and reports.

## Consequences
* A QuickBooks source is one company; a second company is a second source, each signed in.
* A Xero sign-in that reaches several organisations reads one, named in the source's settings.
* Both connectors rest on vendor files rather than documentation pages; the catalog says so, and recorded cassettes
  replace the synthetic ones when DCS has its apps.
