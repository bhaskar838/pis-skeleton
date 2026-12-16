# ADR-0107: T-06, the insights feed: across tools, filters, pins, share links, open proposals
- Status: Accepted (P3-T8c2). Builds on ADR-0088 (results in the tenant DB), ADR-0105 (every block, evidence) and
  ADR-0106 (deciding proposals)
- Date: 2026-12-16
- Spec references: §9.2 T-06 ("Cross-tool insights, filters, pins, share link (internal), action proposals with
  approve/reject (no execution)"), §7.6; Phase 3 plan P3-T8c2

## Context
Each run's insights could be read only on that run's page (T-05). Nothing showed what all the organisation's tools
say together, and nobody could keep an insight in view for the team or send a colleague to one.

Insights, proposals and decisions live in the tenant's `results` schema. data-api reads them as `<tenant>_ro` and
never writes. control-api never opens a tenant database (plan D9); writes go through a workflow on queue `results`,
which the tool runner serves (ADR-0106).

## Decision

### 1. The feed reads what each tool says now, unless asked for more
`GET /v1/insights` (data-api, `insights:read`) lists insights across tools, newest first, 20 to a page with a keyset
cursor (created, run, position: a run's insights keep the tool's order).

By default it reads only each tool's latest run that kept insights (`scope=latest`). A tool that runs every night
would otherwise fill the feed with yesterday's copy of today's numbers. `scope=all` reads every run.

Filters are `tool_id`, `importance` (any of; the page asks for "this level and above"), `since`, `q` (words in the
title or summary, matched literally: `%` and `_` are escaped) and `pinned`. Every filter is a bind parameter.

Each item carries its run and tool, whether it comes from the tool's latest run, its pin, and the proposals of its
run that its `action_proposal` blocks show (with their decisions), so the feed draws the same cards as T-05.

`GET /v1/insights/tools` gives the tools that have insights, for the filter. A run kept for a contract test (P3-T2b)
is never read: not in the feed, the tools, one insight, or the proposals.

### 2. A pin is the organisation's
Tenant schema 0016 (CBM 0.15) adds `results.insight_pin` (insight, who, when). A pin is shared: T-06 shows the
pinned insights to every member above the feed, whoever pinned them. A personal bookmark would need a per-person
table and adds little for teams this size.

Pins are read in every run, whatever the scope: they are a person's choice, and they do not age out with the next
run. Pinning `PUT /v1/insights/{insight_id}/pin` and unpinning `DELETE …/pin` (control-api) run
`InsightPinWorkflow` on queue `results` and wait, as for a decision.

The tool runner's `results.pin_insight` checks the insight is in the caller's tenant (`not_found` otherwise) and keeps
the first pin: pinning again, or unpinning what is not pinned, answers `unchanged`. So both routes can be repeated
without an idempotency key.

A change is audited in the organisation's chain (`insight.pinned`, `insight.unpinned`, with run and tool). The live
event `insight.updated` has IDs and the new state only. Unpinning removes the row: the history is in the audit chain.

Pinning needs a new permission, `insights:pin`: owners and admins (all permissions), data managers and analysts.
Viewers read pins but do not curate what the whole organisation sees.

### 3. The share link is internal
Each insight has an address in the app, `/insights/{id}`, served by `GET /v1/insights/{insight_id}`. Opening it
needs a signed-in member of the organisation with `insights:read`. data-api reads only the caller's tenant, so another
organisation's member, or anyone with a wrong ID, gets "not found". The page's "Copy link" button copies that
address. There is no token or public link.

### 4. Open proposals across tools
`GET /v1/proposals` (data-api) lists proposals across tools, newest first with a cursor, `open` by default (or one
status, or `any`), each with its run, tool and decisions. T-06 shows the 20 newest open ones beside the feed with
ADR-0106's card and controls. Deciding stays `POST /v1/proposals/{proposal_id}/decisions`. Nothing is executed.

### 5. The page
`apps/web/app/(app)/insights` (T-06; the nav item is no longer "soon"):

- the filters are a GET form, so every view can be linked and reloaded (`lib/feed.ts` reads and writes them);
- then Pinned (up to 6) and the feed, each insight drawn by `InsightView` under a line with its tool, its run (a link
  to T-05), "an earlier run" when it is not the latest, who pinned it, and Copy link / Pin;
- "Older insights" follows the cursor.

Names of who pinned or decided follow ADR-0106: "You", a member's name for people with `members:read`, else
"A colleague".

## Consequences
- Every new route is in the isolation suite. Positive controls check that A pins its own insight while B's is not
  found from A, and that B's feed shows no pin.
- The tenant migration test now lists every `results` table. It had missed `tool_run_log` since tenant schema 0015
  (P3-T7c1).
- H-01's "latest insights" (P3-T9d) can read `GET /v1/insights?limit=…`.
- Visual snapshots of the feed wait with P3-T8b2 for P3-T16's Playwright journey.
