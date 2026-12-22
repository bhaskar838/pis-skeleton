# ADR-0140: LinkedIn Ads: each ad's daily analytics in Rest.li's query syntax, waiting for LinkedIn's approval
- Status: Accepted (P4-T7j3). Builds on ADR-0122 (the OAuth broker), ADR-0137 §2 (sources that wait for a vendor's
  approval), ADR-0138 (the lookback)
- Date: 2026-12-22
- Spec references: §5.3.1 (ad platforms at daily grain per ad), §5.4, §5.5, §6.4, R7, §14.2; Phase 4 plan D9, D10,
  P4-Q3

## Context
* LinkedIn's Advertising API is open only to apps LinkedIn approves (P4-Q3): built from the published documentation
  with synthetic cassettes, and shown as waiting until approved. Its OAuth is the three-legged authorization code
  flow; access tokens last 60 days; refresh tokens (a year, renewed by each refresh) are for approved Marketing
  Developer Platform partners.
* Every request names the API version (`Linkedin-Version: 202611`, each version supported at least a year) and Rest.li
  2.0. `adAnalytics` takes Rest.li's query syntax, `dateRange=(start:(year:2026,month:3,day:1),end:(...))` and
  `accounts=List(urn%3Ali%3AsponsoredAccount%3A123)`: its parentheses, colons and commas are structure and must not be
  percent-encoded, while the URN inside is. It **does not page** and answers at most 15,000 elements.

## Decision

### 1. LinkedIn (`oauth_providers/linkedin.yaml`)
The authorization page and token endpoint at `www.linkedin.com/oauth/v2`, `r_ads` and `r_ads_reporting`
(space-separated), no PKCE (not documented), rotating refresh tokens, and `vendor_approval` (ADR-0137 §2): until
DCS's LinkedIn app is set up on a deployment, S-03 says LinkedIn has not approved it and offers files.

### 2. LinkedIn Ads (`connectors/linkedin_ads`)
OAuth only; the ad account a setting (its digits). One stream, `creative_analytics`: `pivot=CREATIVE` and
`timeGranularity=DAILY` for the account, so one element per ad per day, with impressions, clicks, landing page
clicks, cost in the account's currency and website conversions. `AnalyticsWindows` takes the range from the request's
parameters (as PayPal's windows do, ADR-0135), reads it 30 days a request (each window's elements stay well under
15,000 for an account with a few hundred ads), and writes each request's query into its address itself, so requests
keeps Rest.li's structure as it is and the URN encoded. The range runs from the cursor less a 30-day lookback
(ADR-0138 §1) to the sync's day; a first sync reads a year. Each sync reads the account once (`/rest/adAccounts/<id>`)
for its currency; each element gets its day (`date`, from `dateRange`), its ad (`creative`, from `pivotValues`), the
currency, a zero for a metric LinkedIn left out and `rowKey` (day and ad). A check reads the ad account.

### 3. Template
An ad's day: impressions, clicks, cost in minor units of the account's currency, website conversions as the
conversions. LinkedIn gives no conversion value here.

### 4. What waits
Everything LinkedIn must approve first (recordings replace the synthetic cassettes then), campaign and campaign group
pivots, conversion values (`conversionValueInLocalCurrency`, not in the reference DCS read), more than 20 metrics a
request, and accounts whose 30-day windows pass 15,000 elements (a shorter window, the connector's next version).

## Consequences
* A LinkedIn source cannot be connected until staff enter the approved app's client ID; S-03 says why.
* A first sync costs 13 requests for a year; an hourly sync two.
