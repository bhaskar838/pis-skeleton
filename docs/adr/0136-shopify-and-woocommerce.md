# ADR-0136: Shopify and WooCommerce: a shop's own sign-in host, GraphQL's throttling, and recorded cassettes
- Status: Accepted (P4-T7h). Builds on ADR-0116 (the Connector SDK), ADR-0122 (the OAuth broker), ADR-0123 (the token
  lifecycle), ADR-0126 (rate limits), ADR-0130 (an account's own server), ADR-0067 (mapping templates)
- Date: 2026-12-22
- Spec references: §5.4, §5.5, §6.4, §8.8 (egress), R7, §14.2; Phase 4 plan D3, D5, D9, D10, P4-Q1, P4-Q2

## Context
* **Shopify** has no API host of its own: every shop is `<name>.myshopify.com`, and its OAuth sign-in, its code
  exchange, its token refresh and its GraphQL Admin API (`/admin/api/<version>/graphql.json`) all live there. Public
  apps created since 2026-04-01, and every public app from 2027-01-01, must ask for expiring offline tokens
  (`expiring=1`): an access token for an hour and a refresh token for 90 days, renewed by each refresh. The API
  limits by query cost (a bucket of 2,000 points refilled at 100 a second on the standard plan, at most 1,000 a query)
  and answers a throttled query with **HTTP 200** and `errors[].extensions.code = "THROTTLED"`. Orders older than 60
  days need `read_all_orders`, granted on request; names, e-mails and phones are protected customer data (level 2).
* **WooCommerce** runs on the business's own WordPress: the owner types the store's address and makes a read-only
  REST API key (a consumer key and secret, HTTP Basic over https).
* P4-Q1 approved synthetic cassettes for vendors without an account, and recordings for WooCommerce and Odoo, which
  run on DCS's build server. P4-T7f shipped Odoo on synthetic cassettes.

## Decision

### 1. A provider's account host (Connector SDK)
A provider file may say `account_host`: the source's setting that names the host (`shop`), the callback's parameter
that names it again (`shop`), the pattern every host fits (`^[a-z0-9][a-z0-9-]{0,59}\.myshopify\.com$`) and an
example, at whose host the file writes its sign-in and token addresses. `Provider.server` takes such a host (bare or as
an https origin) as the account's server, as it takes a regional one (ADR-0130); `authorize_url_for` and
`token_url_for` put the provider's paths there. control-api's start reads the source's `shop` and sends the browser
there (none named: `409 oauth-account-needed`, before a state is kept); the callback's `shop` must be the same, or it
is refused as `server_invalid` before the code goes anywhere; the acquire worker exchanges the code at the shop,
behind the egress guard (that host only), and keeps the shop as the token set's server, where `TokenWorkflow` sends
every refresh. `token_params` go with the code's exchange (`expiring=1`). The vendor simulator drops account hosts, as
it drops regions. Shopify's callback also carries an `hmac` signed with the app's secret: DCS's own state is signed,
single-use and bound to the source, and the code is worth nothing without the secret, so the hmac is not checked.

### 2. The status an answer means (Connector SDK)
`RestConnector.answer_status(response)` says what status an answer means; by default its own. Shopify reads a 200
with `THROTTLED` as a 429 whose `Retry-After` is the time until the bucket holds the query's cost (its
`requestedQueryCost` less `currentlyAvailable`, at `restoreRate`; a second when it does not say, a minute at most), so
the session's `Retrier` holds the source's bucket and asks again as for any 429 (ADR-0126); `ACCESS_DENIED` is a 403;
any other error in a 200 is a 422, a changed API that fails the stream unretried. Pages, `call` and `check` all read it.

### 3. Shopify (`connectors/shopify`)
OAuth only, with the `shopify` provider (`read_orders`, `read_customers`, `read_products`, comma-separated). The API
version is pinned (`2026-10`, supported until 2027-10). Orders, customers and products are read by last change:
`updated_at:>='<cursor>' AND updated_at:<='<sync start>'`, sorted by `UPDATED_AT`, pages of 50 orders or 100
customers or products (each query well under 1,000 points), `ShopifyPages` following `pageInfo.endCursor`. Only fields
the 2026-10 reference documents, money as the `shopMoney` text, no addresses. A check reads the shop's name.

### 4. WooCommerce (`connectors/woocommerce`)
The store's https address (`url`, a spec `hosts` setting) and a key pair; `/wp-json/wc/v3` under it, the path in each
request so the vendor simulator serves the cassettes' paths. 100 a page by `page` up to `X-WP-TotalPages`
(`WooPages`). Orders and products by last change (`modified_after` from the cursor, `modified_before` the sync's start,
in UTC with `dates_are_gmt`, sorted by `modified`); the cursor is `date_modified_gmt`. The reference lists neither
filter, but a WooCommerce 11.4.1 store's own route index does, for orders and products only: customers take no filter
by change, and WordPress ignores a parameter a route does not name, so customers are read whole on every sync, by ID,
and only the `customer` role (`role=all` brought the store's administrator). `_fields` asks only for what the
templates and the cursor read: no addresses, no notes, no metadata. A check lists one order; a key the store does not
know is answered 401 `woocommerce_rest_cannot_view` (`unauthorized`).

### 5. Recorded cassettes (Connector SDK, P4-Q1)
`cassette.Recorder` is a transport that sends each request on and keeps the exchange: the fake credentials tests send
in place of the request's headers, every real text it is given (the store's address, the key) replaced wherever it
shows, only the response headers named. WooCommerce's and Odoo's cassettes are recordings from instances on the build
server (WordPress 7.2 with WooCommerce 11.4.1; Odoo 18), bound to its loopback, seeded with made-up data, reached
through an SSH tunnel and torn down after; `synthetic: false`. Shopify's stay synthetic until DCS has a development
store (P4-Q1). The recordings changed two things the references did not show: WooCommerce's customers (§4), and Odoo's
partners, which with archived records included are also Odoo's own (the company, its users, OdooBot, the public user,
user templates): the partners stream now reads customers and vendors only (a `customer_rank` or `supplier_rank` above
0), archived ones too. Odoo's golden rows are now the recorded database's.

### 6. Templates
Shopify: an order (cancelled, fulfilled, else by its financial status; its payment status; totals, tax and discount in
minor units), a customer (its names, else its e-mail, else its ID), a product (active when `ACTIVE`). WooCommerce: an
order (its status; paid when `date_paid_gmt` is set; total, tax, discount, shipping), a customer, a product (its SKU
or ID; sold when `publish`). Times without a zone are UTC.

### 7. What waits
Shopify's line items, variants, fulfilments, transactions and refunds (bulk operations suit them: nested connections
cost too much per page), `read_all_orders` and protected customer data (P4-Q2: DCS's app asks Shopify for both), and
its webhooks; WooCommerce's line items, refunds, coupons and webhooks.

## Consequences
* A Shopify sync without `read_all_orders` sees the last 60 days of orders only; the orders stream's description says
  so wherever streams are listed.
* A throttled Shopify query waits inside the sync, holding every worker's bucket for the source, instead of failing.
* Recorded cassettes show what the vendors really answer; the build server can record them again (`Recorder`).
