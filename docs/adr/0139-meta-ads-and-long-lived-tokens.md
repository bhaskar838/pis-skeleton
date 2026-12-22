# ADR-0139: Meta Ads: each ad's daily insights, and a short-lived token traded for a long-lived one
- Status: Accepted (P4-T7j2). Builds on ADR-0122 (the OAuth broker), ADR-0123 (the token lifecycle), ADR-0136 §2 (the
  status an answer means), ADR-0138 (the lookback)
- Date: 2026-12-22
- Spec references: §5.3.1 (ad platforms at daily grain per ad), §5.4, §5.5, §6.4, R7, §14.2; Phase 4 plan D9, D10

## Context
* Facebook Login's code buys a **short-lived** user token (about an hour). A second request
  (`grant_type=fb_exchange_token`) trades it, server-side, for a **long-lived** one, about 60 days. Meta has no
  refresh tokens: a lapsed long-lived token means signing in again. `ads_read` reads the ad accounts of the people
  with a role on DCS's app until Meta's App Review grants it advanced access, for everyone's.
* The Marketing API's insights (`/act_<id>/insights`) give one row per ad per day with `level=ad` and
  `time_increment=1`; results come as lists of actions and their values; Meta restates them within its attribution
  window and keeps 37 months. It answers a refused token, a permission and its rate limits mostly with **400** and an
  error code, and says how long to wait in `X-Business-Use-Case-Usage`.
* The changelog lists Graph API v26.0 (2026-07-29) and the Marketing API's table v25.0 as newest; the connector pins
  v25.0, which the Marketing API supports.

## Decision

### 1. A second grant (Connector SDK, acquire worker)
A provider file may say `exchange_grant`, only for a provider without refresh tokens: right after the code's exchange,
the acquire worker sends that grant to the same token endpoint, behind the same egress guard, with the first access
token under the grant's own name, and keeps the long-lived answer (its `expires_in`, else the provider's
`access_lifetime_s`). An answer without a token to trade is `vendor_error`; nothing is kept. As for any provider
without refresh tokens, `TokenWorkflow` asks the owner to sign in again when the token lapses (ADR-0123).

### 2. Meta (`oauth_providers/meta.yaml`)
The dialog at `www.facebook.com/v25.0/dialog/oauth`, the token endpoint at `graph.facebook.com/v25.0`, `ads_read`,
comma-separated scopes, no PKCE, no refresh tokens, `exchange_grant: fb_exchange_token`, 60 days when the answer says
nothing.

### 3. Meta Ads (`connectors/meta_ads`)
OAuth only; the ad account a setting (`ad_account_id`, its digits, `act_` allowed). One stream, `ad_insights`:
`level=ad`, `time_increment=1`, the campaign and ad set, impressions, reach, clicks, spend, actions and action values,
`time_range` from the cursor less a 28-day lookback (ADR-0138 §1) to the sync's day (a first sync from `start_date`,
else a year back), 500 a page, `MetaPages` following `paging.cursors.after` while there is `paging.next`. Each row gets
its purchases and their value (Meta's `purchase` action, every channel's together; the pixel's own count is not added
again), a zero for a metric Meta left out, and `rowKey` (day and ad). `answer_status` reads code 190 as 401, codes 4,
17, 32, 613, 80000 and 80004 as 429 with the wait Meta estimates (at least a minute, at most an hour), 10 and 200 to
299 as 403. A check reads the ad account's name.

### 4. Template
An ad's day: impressions, reach, clicks, spend and purchase value in minor units of the account's currency, purchases
as the conversions. Days are the ad account's time zone's, as Meta reports them.

### 5. What waits
Asynchronous report runs for accounts too large for one synchronous read (code 100, subcode 1487534), other
conversion types than purchases (they stay in the actions' child tables), breakdowns (age, gender, placement), Meta's
App Review for advanced access (P4-Q2), and Graph API v26.0 or later as the connector's next version.

## Consequences
* A Meta source asks its owner to sign in again about every 60 days.
* A rate-limited Meta sync waits inside the sync, holding the source's bucket, as Meta says.
