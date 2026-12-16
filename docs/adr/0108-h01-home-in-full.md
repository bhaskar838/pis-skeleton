# ADR-0108: H-01 in full: health strip, attention, toolkit and latest insights
- Status: Accepted (P3-T9d). Builds on ADR-0070 (the DRP), ADR-0093 (the toolkit), ADR-0104 (sandbox minutes),
  ADR-0106 and ADR-0107 (proposals, the feed)
- Date: 2026-12-16
- Spec references: §9.2 H-01 ("Pipeline health strip, freshness, DQ score, 'Needs your attention' tasks (reviews,
  re-auth), toolkit summary, latest insights", P0 shell → P3 full); Phase 3 plan P3-T9d

## Context
H-01 has been a shell since P0-T12: the workspace's status, setup tasks, and three empty panels. Every figure it
should show now has an API: sources and their last runs (control-api), the latest DRP and open reviews (data-api),
the toolkit and its recommendation (control-api), the feed and open proposals (data-api, ADR-0107).

## Decision

### 1. No new API
The page reads the routes the other pages read, in parallel, and only once the workspace is `active`: a tenant
that is still being provisioned has no database yet. Each part reads only what the person may read and is left out
otherwise:

| Part | Reads | Needs |
| --- | --- | --- |
| Sources tile | `GET /v1/sources` | `sources:read` |
| Freshness | the DRP, else the sources | either |
| Readiness and quality tiles | `GET /v1/drp` | `studio:read` |
| Mapping reviews waiting | `GET /v1/reviews?status=open` | `studio:read` |
| Proposals to decide | `GET /v1/proposals` | an approval permission |
| Toolkit | `GET /v1/toolkit/activations` and `/recommendation` | `tools:read` |
| Latest insights | `GET /v1/insights?scope=all&limit=3` | `insights:read` |

A viewer sees attention and the latest insights only. A summary endpoint would save a few round trips. But it would
need a second place where each of these permissions is checked, so it can wait until the page is measured as slow.

### 2. Figures are counted, never guessed (`lib/home.ts`)
- **Sources:** how many, how many need attention (in error, or the last file failed or was quarantined), how many are
  paused.
- **Freshness:** the newest data in core is the DRP's smallest `freshness_hours` plus the time since the profile was
  made. Without a profile it is the newest file a source received. It is shown as a time ("Newest data 6 hours ago")
  with no colour: what counts as stale differs by business, and no panel setting says it yet.
- **Readiness:** the domains `READY`, and how many `PARTIAL`, counted from the profile, which lists every domain.
- **Data quality:** the row-weighted mean of the entities' `dq_score`. It stays null until P7's rules run, so the
  tile says "Not scored yet".

### 3. "Needs your attention"
The page lists:

- two-factor authentication and the setup tasks, as before;
- the open mapping reviews ("50+" past the first page);
- up to three sources whose last file needs attention, each linked to its runs;
- the open proposals whose level this person may decide (ADR-0106's rule), linked to T-06.

Re-authorising a connector has nothing to show until connectors arrive (P4).

### 4. Toolkit and insights
The toolkit panel says:

- how many tools run and how many are paused;
- how many primary or secondary recommendations are not in the toolkit yet;
- the month's sandbox minutes against the quota.

Latest insights are the three newest from any run. Each links to its share page (`/insights/{id}`), with its tool,
age and importance, and the title shown as text.

## Consequences
- The H-01 shell's empty "Pipeline health" panel and its "arrives in the next release" text are gone.
- If later phases add figures to the strip (P4 connectors, P7 quality), they read their own routes the same way.
