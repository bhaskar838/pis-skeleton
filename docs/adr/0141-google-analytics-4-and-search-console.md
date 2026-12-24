# ADR-0141: Google Analytics 4 and Search Console: aggregated reports, said so
- Status: Accepted (P4-T7k). Builds on ADR-0138 (the lookback; the Google provider), ADR-0116 (the Connector SDK),
  ADR-0067 (mapping templates)
- Date: 2026-12-22
- Spec references: §5.3.1, §5.4, §6.4, R7, §14.2; Phase 4 plan D9, D10

## Context
* GA4's Data API answers **reports**: rows of dimensions and metrics, never a visit or an event (those only through
  GA4's BigQuery export). The plan asks that the UI say so. Rows come positionally (`dimensionValues`,
  `metricValues`) in the order asked, 10,000 a page by `offset` up to `rowCount`; revenue is in the property's currency
  and days in its time zone, which the Admin API's property gives. Google finishes a day a day or two late.
* Search Console answers the **top rows** of clicks, impressions, click-through rate and average position by the
  dimensions asked, 25,000 a page by `startRow`, at most 50,000 rows a day per search type, 16 months back, final data
  two to three days late, anonymised queries left out. The site is a URL-prefix property (`https://www.example.com/`) or
  a domain property (`sc-domain:example.com`), encoded in the path.
* The CBM's `web_traffic_daily` holds a day's traffic by source and medium; it has no place for search queries and
  their positions.

## Decision

### 1. Aggregated, said so
Each stream's title and description say it is aggregated (`Traffic by day (aggregated)`: "Aggregated, not visits or
events"; `Search performance by day (aggregated)`: "Aggregated top rows, not every search"), and S-03's stream
picker shows each stream's title and description. Both use the `google` provider (`analytics.readonly`,
`webmasters.readonly`) and the lookback (3 days).

### 2. Google Analytics 4 (`connectors/google_analytics_4`)
The property a setting (its digits). One stream, `traffic_daily`: `runReport` per day, session source, medium,
campaign and device category, with sessions, total users, new users, views, engaged sessions, key events (GA4's
conversions) and total revenue; rows of all zeros left out; `ReportPages` by `offset` while fewer than `rowCount` were
read. Each sync reads the property once from the Admin API (`HOSTS`: `analyticsadmin.googleapis.com`; at the vendor
simulator, the same path under its address) for its currency. Each row is named from the order asked, its day written
`YYYY-MM-DD`, its currency added and its identity (`rowKey`: day, source, medium, campaign, device). A first sync from
`start_date`, else a year back. A check reads the property's report metadata.

### 3. Search Console (`connectors/google_search_console`)
The site a setting (either form, checked by pattern). One stream, `search_performance`: web search, final data, by
date, query, page, country and device; `RowPages` by `startRow` while a page is full. Each row's keys are named, a
missing metric is zero, and its identity is `rowKey`. A first sync reads 16 months. A check lists the sites.

### 4. Templates
GA4: a `web_traffic_daily` row: source, medium, device (a smart TV other), sessions, users, new users, views, key
events as conversions, revenue in minor units of the property's currency. **Search Console has no template**: the
CBM has no place for queries and positions, and putting clicks into sessions would be wrong. Its batches go to the
rules and to a person (D-04), as any untemplated table does, until a CBM entity for search performance (a CBM
change, its own ADR) exists; recorded in OPEN_QUESTIONS as P4-Q12. *(Since P5-T7c it exists, and the template with it:
ADR-0165.)*

### 5. What waits
GA4 landing pages and countries (more dimensions, more rows), several reports a request (`batchRunReports`), and the
BigQuery export's events; Search Console's other search types (image, video, news, Discover) and its CBM entity.

## Consequences
* GA4 rows are as fine as the report: a day's traffic by source and medium, never per visit.
* A Search Console source lands its data and waits for a mapping until the CBM has a place for it.
