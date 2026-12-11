# ADR-0075: The review queue's priorities and bulk decisions, and the basic readiness report
- Status: Accepted (P2-T13c). Builds on ADR-0063 (review items and decisions), ADR-0070 (the Data Readiness Profile)
  and ADR-0072 (accepting a version replaces the live one)
- Date: 2026-12-11
- Spec references: §9 D-04 (review queue: every pending item with priority and bulk actions), D-09 (data readiness
  report, basic in P2); Phase 2 plan P2-T13c

## Context
Review items carry a kind, a status and a payload of reasons, with no priority (ADR-0063). D-04 must rank them and
let a person decide several at once. Decisions already have a route, one version at a time
(`POST /v1/mappings/{spec_id}/decision`), which runs a workflow and waits for it.

The Data Readiness Profile (ADR-0070) is a document of counts, shares and dates. D-09 must show it to a person and
say what to connect next ("connect X to improve Y").

## Decision
### 1. Priority comes from what an item holds back
The web app ranks items from their kind and reasons (`apps/web/lib/reviews.ts`); the API stores no priority.
- **High**: nothing reaches the business model. A dataset that could not be mapped, or a mapping whose dry run
  failed while no other version of the dataset is live.
- **Medium**: a mapping that waits for a person or for its dry run, or a failed dry run on a dataset whose live
  version keeps loading. Kinds from later phases are medium until their phase ranks them.
- **Low**: a new version of a dataset whose live mapping keeps loading.

The queue lists the most urgent first, then the newest. It filters by status and kind, 100 items a page.

### 2. Bulk decisions reuse the one-version route
A bulk action is a server action that sends the existing decision request for each chosen version, four at a time,
and reports each outcome. No bulk route is added, so the API checks every decision exactly as it checks the
Workbench's: permission, status, a live version. One failure does not stop the others. At most 50 versions go in
one action.
- **Reject**: any open mapping version.
- **Accept**: only a version whose dry run passed and which replaces nothing live. A failed or missing dry run, or
  a live version that accepting would supersede and rebuild (ADR-0072), is decided in the Workbench, where the
  person sees what failed or what changes.
- The person confirms first. The buttons need `mapping:approve`; the queue itself needs `studio:read`.
- Items without a version (an unmapped dataset) are not selectable. Dismissing an item has no route yet; it waits
  for a phase that needs it.

### 3. The readiness report reads the profile as it is
D-09 (`/studio/readiness`, `studio:read`) shows the latest profile (`GET /v1/drp`). Everything on it comes from the
document, by fixed rules in `apps/web/lib/readiness.ts`:
- each domain's readiness as the profile says it, its entities with rows, its rows, the longest history among its
  facts (else its dimensions) and the average share of commonly needed fields filled;
- the business signals (revenue model, B2C share, locations, currencies, channels);
- suggestions: a missing domain names what usually fills it (a fixed sentence per domain; the generic domain asks
  for nothing); a partial one names what keeps it from READY: no fact with rows, or each entity under 0.8 with its
  three least-filled fields.
- A document of another DRP version is not shown. Before the first load there is no profile, and the page says
  how to get one.

## Consequences
- A bulk action of 50 versions sends 50 requests; each waits for its workflow (ADR-0063 §4). That is enough for
  P2's volumes; a bulk route would come with a measured need.
- Ranking in the web app keeps the API simple; when another client needs the same order, the rule moves to
  data-api with the kinds that later phases add.
- The suggestions are fixed text, not advice from a model: the same profile always gives the same suggestions.
  P7's full report adds data quality and freshness.
