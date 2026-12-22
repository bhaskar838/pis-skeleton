# ADR-0137: Amazon Seller: a sign-in page that names DCS's app, and sources that wait for the vendor's approval
- Status: Accepted (P4-T7i). Builds on ADR-0122 (the OAuth broker), ADR-0123 (the token lifecycle), ADR-0126 (rate
  limits), ADR-0133 (a value kept from the callback), ADR-0067 (mapping templates)
- Date: 2026-12-22
- Spec references: §5.4, §5.5, §6.4, R7, §14.2; Phase 4 plan D5, D9, D10, P4-Q1, P4-Q2, P4-Q3

## Context
* Amazon's Selling Partner API needs DCS's app registered and **approved by Amazon before any call**, its sandbox
  included (P4-Q3: built from the published documentation and models, synthetic cassettes, shown as waiting until
  approved).
* Its sign-in is Login with Amazon, but not quite OAuth's: the seller goes to their store's Seller Central
  (`https://sellercentral.amazon.in` for India) at `/apps/authorize/consent`, which names DCS's app by its **SP-API
  application ID**, a different value from the LWA client ID, and takes no response type, scope or PKCE. Amazon sends
  the browser back with `state`, `selling_partner_id` and `spapi_oauth_code` (five minutes); the code is exchanged at
  `https://api.amazon.com/auth/o2/token` with the LWA client ID and secret. Access tokens last an hour.
* The API answers at a region's endpoint (`sellingpartnerapi-eu` serves India and Europe, `-na`, `-fe`) with the token
  in `x-amz-access-token` and a `user-agent` naming the caller. Orders v0 (`getOrders`) is marked deprecated; the Orders
  API 2026-01-01 (`searchOrders`) replaces it, at 0.0056 requests a second with a burst of 20.

## Decision

### 1. A sign-in page that names DCS's app (Connector SDK, control-api, web)
A provider file may say `app_id_param` (Amazon: `application_id`): the sign-in address then carries DCS's app ID under
that name with the state and the callback address, and nothing else of OAuth's (`authorize_url(..., app_id=)`); a
page that takes one takes no PKCE. The app ID is a third panel value beside the client ID and secret
(`electricals.oauth_<provider>_app_id`, generated from the provider files, staff admins only). The web callback passes
`spapi_oauth_code` on as the code and `selling_partner_id` as a value the callback names; the `amazon` provider keeps
it with the tokens (a `keep` from the callback, pattern `^[A-Z0-9]{8,32}$`), as QuickBooks' company is kept. The vendor
simulator's page is OAuth's own, so a simulated provider drops `app_id_param`.

### 2. Sources that wait for the vendor (P4-Q3)
A provider file may say `vendor_approval`: the vendor approves DCS's app before any call. Approval shows on a
deployment as the app being set up there: its client ID, and its app ID where the page takes one. Until it is, `GET
/v1/connectors[/{id}]` marks the auth `awaiting_approval: true`, S-03 says the vendor has not approved DCS's app yet
and offers the vendor's reports as files instead of a sign-in, and a start is refused before a state is kept (`503
oauth-awaiting-approval`, where any other provider's missing app stays `oauth-app-missing`). Nothing waits at the
vendor simulator, which signs every provider in. LinkedIn's advertising API (P4-T7j) uses the same flag.

### 3. Amazon Seller (`connectors/amazon_seller`)
OAuth only, with the `amazon` provider; the region a setting (`eu` by default, `na`, `fe`). Orders by `searchOrders`
(`/orders/2026-01-01/orders`), changed from `lastUpdatedAfter` (the cursor, inclusive; a first sync two years back,
as far as Amazon keeps orders) to `lastUpdatedBefore`, two minutes before the sync's start as Amazon requires; with
`includedData=PROCEEDS,FULFILLMENT` only, so no buyer and no address is ever asked for (no restricted data token);
100 a page, the next by `paginationToken` while the answer has `pagination.nextToken`; every marketplace of the
region (the 2026-01-01 search no longer needs them named). The cursor is `lastUpdatedTime`. The spec's rate is the
usage plan's (0.0056 a second, burst 20, fixed, per seller's credential): a large seller's first sync takes hours, an
hourly sync a page or two. A 403 whose error code is `Unauthorized` is a token Amazon refused (`unauthorized`, so the
token is refreshed); any other 403 is `forbidden`. A check asks for one order changed in the last day.

### 4. Template
An order: its ID as the number, created time, Amazon's fulfilment status as the CBM's (`UNSHIPPED` paid, `SHIPPED`
and `PARTIALLY_SHIPPED` shipped, `CANCELLED` cancelled, `PENDING*` pending), paid once unshipped or shipped, the
grand total in minor units of its currency (empty for a cancelled order without proceeds), the channel Amazon unless
`NON_AMAZON`. Items are the rules' child table.

### 5. What waits
Everything Amazon must approve first: the cassettes stay synthetic, written from Amazon's published models (field
names the model's summary gave are checked when DCS's app is approved, P4-Q2), and recordings replace them then.
Other stores' Seller Central addresses (one provider file has India's), order items' prices and fees, the Finances
API's settlements, reports, and restricted data (buyers, addresses).

## Consequences
* An Amazon source cannot be connected on a deployment until staff enter the approved app's IDs; S-03 says why.
* A provider whose page takes an app ID needs three panel values; the panel's list grows with the provider files.
