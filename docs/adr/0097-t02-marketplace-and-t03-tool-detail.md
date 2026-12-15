# ADR-0097: T-02, the marketplace, and T-03, a tool's page
- Status: Accepted (P3-T9b2)
- Date: 2026-12-15
- Spec references: §9.2 T-02, T-03; Phase 3 plan P3-T9b; ADR-0093, ADR-0095, ADR-0096

## Context
The marketplace's API serves each tool offered, one tool's requirements in words, and the recommendation's flag
for each requirement (ADR-0096). T-01 already shows the recommendation and activates tools (ADR-0095). T-02 lists
every tool. T-03 shows one, and is where T-01 and T-02 link a tool's name.

## Decision

### 1. T-02 (`/toolkit/marketplace`)
- The page needs `tools:read`. It reads the marketplace, the latest recommendation (a 404 means none yet) and the
  activations together.
- The search is a plain GET form (`q`, at most 100 characters). The categories are links built from the API's
  `categories`, each keeping the search. "All" comes first and counts every offered tool, and the chosen category
  is marked `aria-current`. A category the API would refuse is dropped from the page's filters instead of being sent.
- Each tool is a card (an `article` named by the tool) with:
  - its name linking to T-03;
  - its category, kind and version;
  - its description and what it shows;
  - its price;
  - whether it may be a primary tool.
- The card's badge is where the tool stands for this organisation. A tool in the toolkit says "In your toolkit"
  (or "Paused"). Otherwise the badge is the latest assessment's status, or "Not assessed yet" for a tool newer than
  that assessment.
- T-02 has no buttons on its cards. T-01 and T-03 activate, so the reasons for a refusal are said in one place.
- No match gives an empty state with a link back to every tool. With nothing offered at all, the page says so.

### 2. T-03 (`/toolkit/tools/[toolId]`)
- The page needs `tools:read`. A tool ID of the wrong shape, or one the marketplace does not offer, is the app's
  404. The page reads the tool, the recommendation, the activations and, for people with `tools:run`, the tool's
  latest run.
- "For your business" shows the badge, the relevance and the explanation's text. It says when the assessment read
  another version, and shows the button T-01 would show (`ActionView`, `actionFor`).
- "What it needs" lists the requirements in the API's words. Each one gets ✓ or ✗ with "Met"/"Missing" for
  screen readers, but only when the latest assessment read the version offered and recorded the flags. Otherwise
  the list is unmarked, with "Assess again". A Locked tool also shows T-01's unlock lines and the upload link.
- "What it shows" names the block types in words, and links to the organisation's latest run of the tool with its
  status. With no run, the page says a sample is not available yet (P3-Q10).
- A side card gives the version, category, kind, price, whether it may be primary, the entities it reads, and
  whether it runs on a schedule.

### 3. Shared pieces
- `lib/marketplace.ts` holds the filters, links, labels, price words and the requirement rows. The price uses
  `formatMoneyMinor`, so INR amounts are grouped the Indian way.
- The activate action now revalidates the whole `/toolkit` layout, so T-01, T-02 and T-03 all show the change.
- T-01's tool names link to T-03.
- The navigation shows "Marketplace" under Toolkit, after "Recommended".

## Consequences
- One activation path and one set of refusal words serve T-01 and T-03.
- A tool newer than the latest assessment shows "Not assessed yet" until an assessment runs. Importing a tool asks
  for every organisation's assessment (ADR-0092 §6), so that state is short.
