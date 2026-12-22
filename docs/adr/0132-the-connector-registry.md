# ADR-0132: M-04, the connector registry: the operator's values and candidate triage
- Status: Accepted (P4-T2b). Builds on ADR-0011 (the control panel), ADR-0126 (rate limits: a lower rate wired here),
  ADR-0128 (the catalog; §6 left this to M-04), ADR-0129 (the Acquisition Router writes the candidates)
- Date: 2026-12-22
- Spec references: §9.3 M-04 ("catalog entries, coverage evidence, versions, enable/disable, per-connector health and
  error rates, catalog candidates triage"), §5.3, §11.1; Phase 4 plan D11

## Context
The catalog's research data comes from the release's seeds, with their evidence, and a deploy's load writes it
(ADR-0128). Plan D11 leaves the operator four values of their own: whether an entry is offered, aliases, notes and a
rate-limit override, all audited. The Acquisition Router keeps every name an owner typed that the catalog did not
know as a `catalog_candidate` (ADR-0129), for staff to triage. ADR-0126 left the override's wiring to this task.

## Decision

### 1. The operator's columns (Control migration 0025)
`connector_catalog` gains `operator_aliases` (at most 20, kept as a search compares names: `catalog.normalise`),
`operator_notes` (staff's words, at most 2,000 characters), `rate_per_second` (above 0, at most 1,000) and
`operator_updated_at`. The load never writes them, nor `enabled`, so a reload keeps them. The app role may update
only these and `enabled`, in platform scope. The catalog's search and the router's match compare a typed name with
the seed's names and the operator's aliases alike.

### 2. Staff routes (`/v1/admin/connectors`, `/v1/admin/catalog/candidates`)
New permissions: `platform:connectors:read` (staff support and above) and `platform:connectors:write` (staff ops
and admins).
* `GET /v1/admin/connectors` and `/{id}`: every entry, offered or not, in the release or not, with the seed's
  evidence, the versions of the connector it names, the active version's rate, and its health: the last seven days of
  that connector's API syncs across every organisation, as finished runs, their outcomes, an error rate (failed and
  partial over finished) and the reason codes of the failed and partial ones. No organisation, source or record is
  named. Reading changes nothing and is not audited.
* `PATCH /v1/admin/connectors/{id}`: the operator's values only. An alias the seed already gives is dropped; a rate
  must be lower than the active version's (a higher one `Rate.of` would ignore), and an entry with no shipped
  connector has no rate to lower. Audited as `catalog.entry_changed` with the fields that changed: the rate and the
  switch as values, aliases as a count, notes as set or cleared, never their words.
* `GET /v1/admin/catalog/candidates?status=`: once per name as a search compares it, with one spelling an owner
  typed, how many organisations typed it, the entry a match or the model suggested, and when.
* `POST /v1/admin/catalog/candidates/triage`: `merge` (with an entry: the name becomes its alias, so the next owner
  who types it gets the entry, and every organisation's row of the name is marked merged with that entry),
  `research` or `reject` (the rows marked). Audited as `catalog.candidate_triaged` with the action, the entry and the
  number of rows, never the name (ADR-0129: names are never logged or audited).

### 3. The rate override reaches the limiter (`acquire_worker`)
The acquire worker's login may read a catalog entry's ID and `rate_per_second`, nothing else of the catalog. A sync,
a check and the token probe read it for the source's connector and pass it to `Limiter.for_source`, which keeps the
lower of the two (ADR-0126 §1): every source of the connector follows it from its next request.

### 4. The pages (`apps/admin/app/(console)/connectors/`, Wheels)
M-04 lists the entries (filtered by name, alias or category, and by view: with a connector, disabled, hypotheses,
not in this release) with their coverage, connector, week and state; an entry's page shows the research data and its
evidence (read-only: a change is a pull request with its evidence), the versions, the week, and the operator's form
to staff who may change it; the candidates page lists names by status with their triage. `lib/registry.ts` holds
the pages' rules (the health's tone, the filters, aliases as typed, the rate's check); the API decides again.

## Consequences
* An operator can stop offering an entry, or slow every source of a connector that a vendor throttles, without a
  release; the research data still changes only with its evidence.
* A merged alias is shared by every organisation: a name one owner typed helps the next. It is never a value from
  an organisation's data, only a tool's name.
* Health counts every organisation's runs together; per-organisation detail stays in each organisation's own pages.
