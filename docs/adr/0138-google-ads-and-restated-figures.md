# ADR-0138: Google Ads: each ad's day, and figures a vendor restates read again
- Status: Accepted (P4-T7j1). Builds on ADR-0116 (the Connector SDK; cursors), ADR-0122 (the OAuth broker),
  ADR-0126 (rate limits), ADR-0058 (facts updated in place), ADR-0067 (mapping templates)
- Date: 2026-12-22
- Spec references: §5.3.1 (ad platforms at daily grain per ad), §5.4, §5.5, §6.4, R7, §14.2; Phase 4 plan D9, D10

## Context
* SPEC §5.3.1 keeps advertising data at daily grain per ad. P4-T7j covers Google Ads, Meta and LinkedIn; it is split
  by connector (j1 Google, j2 Meta, j3 LinkedIn), each with what its platform needs of the SDK.
* Ad platforms **restate** a day's figures: a conversion is counted when it happens, days after the click it is
  credited to, so a day read once keeps changing for weeks. A cursor that only moves forward never sees that.
* The Google Ads API (v26, supported until November 2027) answers GAQL queries at `googleAds:search`, 10,000 rows a
  page, with proto3 JSON: camelCase names, 64-bit numbers as text, and **zero values left out**. Developer tokens were
  sunset on 2026-09-09: access is the Google Cloud project's level (Explorer: 2,880 operations a day in production),
  shared by every owner who signs in to DCS's app.

## Decision

### 1. A lookback (Connector SDK)
`RestStream.lookback`: a stream whose date-time cursor marks figures the vendor restates starts each read that long
before its state and admits every record from there again, the state's boundary records included; the loader keeps
one row per record, updated in place (ADR-0058). `CursorTracker(..., keep=)` keeps the original state when the read
finds nothing newer, so a lookback never moves a cursor back and two quiet syncs never compound it.

### 2. Google (`oauth_providers/google.yaml`)
One provider for Google Ads now and Analytics and Search Console next (P4-T7k): Google's web-server flow, PKCE,
`access_type=offline` and `prompt=consent` (a refresh token is answered only at a consent), static refresh tokens,
space-separated scopes per stream (`adwords` here). Google verifies an app that asks for these scopes before more than
a hundred people may sign in (P4-Q2).

### 3. Google Ads (`connectors/google_ads`)
OAuth only; the account (`customer_id`, ten digits, dashes allowed) and, for an account reached through a manager,
the manager (`login-customer-id`). One stream, `ad_performance`: GAQL over `ad_group_ad` with `segments.date`, so one
row per ad per day, with its campaign and ad group, impressions, clicks, cost in micros, conversions, their value and
the account's currency; `BETWEEN` the cursor less a 30-day lookback and the sync's day; a first sync from
`start_date`, else a year back; pages by `pageToken` while the answer has `nextPageToken`. Each row gets back the
metrics proto3 left out (as `0`) and its identity as one value, `rowKey` (day, ad group, ad), so a template keys on it
and a day read again updates its rows. The rate is DCS's app's across every owner (`scope: app`, 0.03 a second, the
Explorer level's day). A check lists the accounts the sign-in reaches.

### 4. Template
An ad's day: impressions, clicks, conversions (fractional), cost from micros (the decimal point six digits from the
end, then the currency's minor units: the DSL has no arithmetic), the conversion value in minor units. The campaign,
ad group and ad stay in `attributes`.

### 5. What waits
Campaign, ad group and ad dimension streams (names and statuses as their own records), keywords and search terms,
`searchStream`, and the Basic access level's higher rate once DCS's project has it: the spec's rate is the ceiling,
which M-04 only lowers, so a higher one is the connector's next version.

## Consequences
* An ads source re-reads its last 30 days on every sync: a few thousand rows for a small account each hour.
* Each lookback day is admitted again, so a day's figures in core follow the platform's latest count.
