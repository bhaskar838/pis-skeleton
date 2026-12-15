# ADR-0095: T-01, the toolkit recommendation page
- Status: Accepted (P3-T9a)
- Date: 2026-12-15
- Spec references: §7.3, §7.4, §9.2 T-01; Phase 3 plan P3-T9a; ADR-0091, ADR-0092, ADR-0093, ADR-0094

## Context
The assessment keeps a recommendation version per tenant: each tool with a status, a relevance, an explanation in
templated words, and unlock hints when it is locked (ADR-0091, ADR-0092). Activation follows the latest
recommendation (ADR-0093). T-01 (`/toolkit/recommendation`) is where a person reads that recommendation and acts on
it. The API decides everything: who may activate, the plan's primary places, whether add-ons are free. The page only
shows what the API says and which button applies.

## Decision

### 1. The page
- The page needs `tools:read`. It reads `GET /v1/toolkit/recommendation` and `GET /v1/toolkit/activations` together.
- With no recommendation yet (404), the page says when a business is assessed and offers "Assess now". Other
  failures show the app's usual API states.
- A line under the header gives the assessment's number and age, the primary places used out of the plan's cap, and
  whether add-ons are free.
- What changed since the previous assessment comes first, one line per change, in the app's own words
  (`changeView`): added, removed, unlocked, locked, moved.
- Then one section per status, in this order: Primary tools, Add-ons, Locked, Not for this business. A status with
  no tools is left out. Within a section, tools keep the assessment's order.
- Each tool is a card (an `article` named by the tool) with its status, category, version, relevance and the
  explanation's text. A tool's name and explanation are always text, never HTML.

### 2. What each tool offers (`actionFor`)
- A tool already in the toolkit shows "In your toolkit" or "Paused", its tier and the version it runs. If the
  recommendation offers a newer minor than the pin and the person may manage tools, "Move to version X" activates it
  again (ADR-0093 §5).
- A locked tool lists the connectors that would unlock it, one line per hint, and links to the upload page.
- With `tools:manage`, a primary tool offers "Activate" while the plan has a primary place free, and says the places
  are taken otherwise. A secondary tool offers "Activate add-on" while add-ons are free, and says they can be bought
  once billing exists otherwise.
- Not relevant tools offer nothing. People without `tools:manage` see the same page without buttons.

### 3. Actions
- Activation is a server action that posts `POST /v1/toolkit/activate` and revalidates the page. A refusal is shown
  as the API's problem words. Success names the tool and the version it runs.
- "Assess again" posts `POST /v1/assessments` (`tools:read`, ADR-0092). The workflow writes the new version later,
  so the page refreshes every three seconds, ten times, and the button stays disabled meanwhile. No assessment
  events reach the browser yet.

### 4. Unlock links
- The connector catalog (S-02) comes in Phase 4. Until then every unlock link goes to `/sources/upload`, and a
  connector's name is read from a small table (`CONNECTORS` in `lib/recommendation.ts`). An ID the table does not
  know is spelt out from the ID itself.
- When S-02 exists, a hint's link goes to its connector. That is the only change this page needs.

### 5. Run reasons
- `lib/toolkit.ts` explains the three entitlement reasons a run can now fail with (ADR-0094):
  `entitlement_not_activated`, `entitlement_paused`, `entitlement_outside_pin`.

## Consequences
- The navigation's Toolkit entry is live, with "Recommended" under it. T-02 to T-04 add their entries in P3-T9b and
  P3-T9c.
- The page holds no rules of its own about the plan. A changed cap or `engine_bay.addons_free` shows on the next
  load.
- Refreshing ten times may miss a slow assessment. The page then shows the old version until it is reloaded. Live
  events replace the refreshes when the realtime gateway carries assessment events.
