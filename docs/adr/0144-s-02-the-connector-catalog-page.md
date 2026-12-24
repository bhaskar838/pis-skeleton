# ADR-0144: S-02, the connector catalog page, and "Request a connector"
- Status: Accepted (P4-T9c). Builds on ADR-0128 (the connector catalog), ADR-0129 (the Acquisition Router's candidates),
  ADR-0132 (M-04's triage), ADR-0095 (T-01's unlock hints)
- Date: 2026-12-22
- Spec references: §5.3, §9 (S-02), §11.1; Phase 4 plan P4-T9c

## Context
ADR-0128 put the catalog behind `GET /v1/catalog` (search by name and words, a category, each entry's coverage and the
connector that reads it when this deployment ships one), but no page read it: S-01's "Connect an app" listed only the
connectors shipped, and T-01's and T-03's unlock links sent a person to upload an export whatever their system. A
person whose system the catalog lacks had no way to say so; ADR-0129 keeps such names as candidates only when they
are typed into the onboarding plan.

## Decision

### 1. The page
`/sources/catalog` (S-02), for `sources:write`, as the API's catalog routes are. A GET form keeps the search (`q`, at
most 100 characters) and one category from the catalog's own list (`catalog/schema.json`'s enum, in words in
`lib/catalog.ts`); a category the address names that the list lacks is dropped, never guessed at. The API answers at
most 100 entries and the page says when it was cut. Each system shows its categories, its coverage in words (§5.3's
five values) and whether the entry is verified; what it offers is `offerFor`: **Connect** (S-03) when an active
connector version ships it and its coverage is `FULL` or `PARTIAL`, else **Upload its exports**. Since P5-T9 also its
database and DCS Bridge, where this deployment has them (ADR-0167); the browser is not offered until it is built.

S-01 and the connector chooser link to it; T-01's and T-03's unlock links (`UNLOCK_HREF`) now go to it, worded
"Bring this data to unlock it".

### 2. Request a connector
`POST /v1/catalog/requests` (`sources:write`, 202, `{name}`: 1 to 120 characters) keeps the name as a
`catalog_candidate` through the same `_candidate` the plan uses: once per organisation and normalised key; an
existing one is only touched, and a guess the plan made for it stays (a request makes none). It needs letters or
digits (422 otherwise). The request is audited as `catalog.connector_requested` with no details: the name is the
organisation's words and stays in the candidate table, which staff triage in M-04 (ADR-0132). Neither the API nor the web app logs it. The form clears the name once sent;
with nothing found, it starts with the search typed.

## Consequences
* A person always has a next step for any system: connect, upload, or ask.
* Candidates now come from two places (the plan and S-02), both through one function, so M-04's counts read alike.
* The page reads the catalog as it is at the deployment's last bootstrap; an operator's `enabled: false` hides an
  entry from it as from search (ADR-0132).
