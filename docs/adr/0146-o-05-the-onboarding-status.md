# ADR-0146: O-05, the onboarding status
- Status: Accepted (P4-T9d). Builds on ADR-0145 (O-02, O-03), ADR-0108 (H-01), ADR-0063 (review items), ADR-0070
  (the DRP), ADR-0092 (the assessment)
- Date: 2026-12-22
- Spec references: §9 (O-05); Phase 4 plan P4-T9d

## Context
SPEC §9's O-05 is a live timeline: connected, ingesting, profiling, mapping ("needs you: N"), readiness, toolkit
ready. Every stage is already counted by an API H-01 or a studio page reads; none says where an organisation is as a
whole.

## Decision
`/onboarding/status`, after O-03 ("Follow progress") and the fifth onboarding step. No new route: the page reads
`GET /v1/sources`, data-api's `/v1/datasets` (200 newest), open `/v1/reviews` (50), `/v1/drp` and
`/v1/toolkit/recommendation`, each only with its permission and once the workspace is active, as H-01 does.
`lib/onboarding.ts` turns them into six stages, each `done`, `active`, `needs_you`, `waiting` or `hidden`:

| Stage | Done when | Needs you when |
|---|---|---|
| Connected | a source exists | a source waits for a new sign-in |
| Ingesting | a source has a succeeded run, none running | a source's last run failed or was quarantined |
| Profiling | every dataset not archived is profiled | |
| Mapping | no open review and a DRP exists (data loaded) | open reviews: "Needs you: N" (N+ past 50) |
| Readiness | a DRP exists (its areas ready, in H-01's words) | |
| Toolkit ready | a recommendation exists (tools offered, or none fits) | |

A stage the person may not read is `hidden`, never guessed. The header shows "Needs you" with the stages waiting
for a person; a finished timeline links to T-01. The page refreshes on the events that move a stage
(`source.status`, `sync.status`, `ingestion.batch.committed`, `dataset.profiled`, `mapping.spec_proposed`,
`review.opened`, `drp.updated`, `toolkit.recommendation_updated`) through `LiveRefresh`.

## Consequences
* O-05 counts what the APIs count; a stage's figure is the API's, so H-01 and O-05 agree.
* The datasets and reviews read are capped; past the caps the page says "N+" (reviews) or counts the newest 200
  datasets, enough for onboarding, which is a tenant's first data.
