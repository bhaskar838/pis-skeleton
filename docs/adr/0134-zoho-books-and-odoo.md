# ADR-0134: Zoho Books and Odoo: one organisation of a regional account, and a database at an address the owner types
- Status: Accepted (P4-T7f). Builds on ADR-0116 (the Connector SDK; `hosts`), ADR-0117 (the egress guard), ADR-0130
  (Zoho's regional sign-in and `api_domain`), ADR-0131 (`stream_for`, `transform`, `call`)
- Date: 2026-12-22
- Spec references: §5.4, §6.4, §8.8 (egress), R7, §14.2; Phase 4 plan D3, D9, P4-Q2

## Context
* **Zoho Books** signs in like Zoho CRM (one Zoho account, its data centre's servers, ADR-0130) and answers at the
  account's `api_domain` under `/books/v3`; every request names one of the account's organisations
  (`organization_id`). Its reference reads a filter by last change on the chart of accounts only.
* **Odoo** runs on Odoo Online, Odoo.sh or the business's own server: the database lives at an address the owner
  knows, with its name, a user's login and an API key (Odoo 14 on). Its external API is XML-RPC and JSON-RPC
  (`/jsonrpc`), which Odoo schedules for removal in Odoo 22 and Odoo Online 21.1, with a JSON-2 API from 19.0. External
  API access on Odoo Online needs a Custom plan.

## Decision

### 1. Zoho Books (`connectors/zoho_books`)
The `zoho` provider gains Zoho Books' scopes; each stream asks for its own and `ZohoBooks.settings.READ` (the
organisations), and the provider's base scopes, which were Zoho CRM's, move to the CRM's streams so a Books sign-in
asks for nothing of the CRM. `stream_for` reads `GET /books/v3/organizations` and takes the organisation the owner
names (`organization_id`), else the default, else the only one (none: `not_found`; several unnamed: `invalid_settings`).
Invoices, contacts, customer payments, bills, items, the chart of accounts and credit notes are read whole on every
sync, 200 a page by `page` while `page_context.has_more_page` is true; the loader keeps one row per record. Zoho Books'
100 requests a minute fit a small business's books. The reference read confirms the invoices', contacts', customer
payments' and settings' scopes; the bills', credit notes' and chart of accounts' scope names and the customer
payments' list key are checked when DCS's app exists (P4-Q2).

### 2. Odoo (`connectors/odoo`)
The owner types the database's https address (`url`, a spec `hosts` setting the egress guard allows), its name and the
login; the API key is the secret. The connector speaks JSON-RPC: `common.authenticate` gives the user's ID (`false`:
`unauthorized`), then `object.execute_kw(..., "search_read", [domain], {fields, offset, limit, order})` reads partners,
customer invoices and vendor bills (`account.move` by `move_type`), payments, products, sale orders and, when the CRM
app is installed, leads (not a default stream). Records changed since the cursor (`write_date`, UTC), oldest first,
500 a page by `offset` until one comes short (`OdooPages`). Archived partners, products and lost leads are read too.
Odoo answers an error as `{"error": ...}` with HTTP 200: an answer without `result` fails the stream. A link
(`[id, "name"]`) becomes an object and an empty field (`false`) a null but for true booleans (`odoo_record`); landing
keeps the page as received. A check authenticates. The key goes in each call's arguments, never a header or a log.

### 3. Templates
A template per stream. Zoho Books maps its documents' statuses, a contact's type, an item's product type and an
account's type to the CBM's words; a payment is in the base currency (`bcy_amount`). Odoo maps a document's `state` and
`payment_state`, a partner's customer and supplier ranks and `is_company`, a payment's direction and state, a product's
type, a sale order's state, and a lead's type and whether it is archived (lost); a draft invoice is dated by when it
was written down.

### 4. What waits
Zoho Books' increments (when its reference reads a filter by last change on each list), its sales orders, estimates,
expenses and journals; Odoo's JSON-2 API (19.0 on; the connector's next version, before Odoo Online 21.1 removes
`/jsonrpc`), its stock moves, purchase orders, employees, invoice lines and multi-company databases.

## Consequences
* An Odoo source reaches a server the owner names; the egress guard still refuses a private or local address, so an
  Odoo behind a firewall needs the Bridge (Phase 5).
* A Zoho account with several Books organisations reads one per source, named in its settings.
