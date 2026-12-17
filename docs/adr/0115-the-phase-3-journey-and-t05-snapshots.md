# ADR-0115: The Phase 3 journey in a browser, and T-05's visual snapshots
- Status: Accepted (P3-T16a, with P3-T8b2; §6 P3-T16b). Builds on ADR-0105 §3 (snapshots with the journey), ADR-0110, ADR-0111
  and ADR-0112 (signed import, the contract test, publishing) and ADR-0113 (gVisor in CI)
- Date: 2026-12-17
- Spec references: §13 P3 (the E2E "fresh tenant: upload corpus files → mapping → DRP → assessment → activate → run
  → revenue chart"); §7.6 (T-05); Phase 3 plan P3-T16 and P3-T8b2

## Context
Every Phase 3 part has its own tests, and `test_runs_docker.py` runs tools end to end below the browser. Nothing yet
walked the whole floor as people do: staff bring a tool in, a new customer's data makes it relevant, the owner turns
it on, runs it and reads the chart. ADR-0105 §3 also left T-05's look untested until a real browser, the app's fonts
and a kept result of the contract's example were there together, which is what this journey builds.

## Decision

### 1. The journey (`tests/e2e/specs/phase3.spec.ts`, serial)
1. **Staff (M-09)** import Revenue by Month and the block showcase (§4) by repository and digest, wait for each
   version's contract test to pass in the sandbox, and publish it.
2. **A new customer**, books in rupees, accepts the DPA. T-01 shows Revenue by Month **locked**, with what unlocks
   it and no button: the business has no invoices yet.
3. It uploads the corpus's Zoho Books invoices (`b_kesari_naturals/zoho_books_invoices.csv`: 45 invoices in
   rupees, pounds and dollars, October to December 2025, one item each). D-04 lists version 1 for review. A CSV's
   one table is named `data` in the Data Studio, so D-04 lists it under that name. In dev and CI the mapping model
   is the fake provider, which returns the rules' draft. That draft maps each row to an invoice, its customer and
   its line, with no amount. The corpus labels put "Item Total" on the line, too. So the owner does what a person
   would in D-03: adds the invoice's `total_minor` (`to_minor(parse_amount(col("Item Total"), "en_IN"), <currency>)`)
   and `currency` (`upper(trim(col("Currency Code")))`), dry-runs, saves version 2 and accepts it. D-07 then
   counts 45 invoices.
4. The load's new DRP asks for an assessment: T-01 now offers Revenue by Month, and "Changes since the last
   assessment" names it. The owner activates it, then the showcase as an add-on.
5. **T-04** runs Revenue by Month. **T-05** follows the run to *Succeeded* and draws the chart. Under "Show the
   figures", December reads as the test computes it from the file itself: the sum of December's rupee rows'
   `round(item total × 100)` paise, ₹16,51,176.36. That figure never comes from the app. Only an amount in the
   base currency has a base amount (ADR-0058). December's one dollar invoice waits for a rate source (P2-Q1) and
   is not counted. The file's "Exchange Rate" column is not read.
6. The showcase's run is T-05 drawing all eleven block types: one snapshot each (§3).

### 2. Staff sign in once per run, as a setup project
Keycloak makes the staff's first login change the password and enrol TOTP, so it can happen only once per stack.
Playwright's `staff` project (`staff.setup.ts`) does it before the journeys and keeps the console session. Specs
that work as staff (phase 0's and this one) open it with `staffContext`, and skip without it. Without
`E2E_STAFF_PASSWORD`, the setup is skipped and so are the staff steps. On a stack whose staff signed in before,
Keycloak refuses the initial password, so the setup skips and the staff steps skip with it. The rest runs, and the
tools a first run published are still there (P3-T16b). The demo config runs the same `staff` project first.

### 3. Snapshots per block, in Playwright's own image
- `InsightView` marks each block with `data-block="<type>"`. The journey snapshots each block on its own
  (`<type>.png` under `phase3.spec.ts-snapshots/`), so a change to one renderer fails one image.
- `time` elements are masked, because relative times change. Animations are off. A block may differ by 1% of its
  pixels (`maxDiffPixelRatio: 0.01`), enough for anti-aliasing but not for a changed colour, label or layout.
- Snapshots are per platform (`{platform}`). CI and the build server run Playwright in
  `mcr.microsoft.com/playwright:v1.65.0-noble`, which pins the browsers and the system fonts. The image is also the
  only way to run it on the build server: Playwright's own install fails on Ubuntu 26.04. Baselines are recorded
  there with `--update-snapshots=missing` and committed. A deliberate change to a renderer re-records its image
  with `--update-snapshots` in the same commit.

### 4. Tools reach the stack as staff get them
`scripts/push_tools.sh [registry] [tool folder ...]` builds, pushes and cosign-signs the reference tools and any
tool folder it is given (`<folder>/Dockerfile`, built from the repository root on the tool base image). It prints
one JSON line per tool, its repository and digest, which the journey reads from `E2E_TOOLS_FILE` (default
`tools.jsonl`, ignored by git).

The showcase (`tests/e2e/tools/showcase`, `e2e.showcase`) is a test fixture and never a reference tool. Its handler
emits the contract's own example (`contracts/examples/insight_result.v1.json`, all eleven block types) with
placeholder files for its artifacts. It needs nothing (`requirements: {"all": []}`), is not primary-eligible, and
reads no view, so every business gets it as an add-on and it passes the contract test on the fixture tenants.

### 5. CI's `e2e-smoke` runs the stack as the build server does
The job installs gVisor, starts compose with `DCS_LAUNCHER_RUNTIME=runsc` (ADR-0113), pushes the tools and runs
Playwright in its image, on the host network, with the staff password from the generated `.env`. The phase 3
journey therefore runs both tools under gVisor in CI.

### 6. What the journey and the demo found (P3-T16b)
- **T-05 after T-04.** T-04 opens a run's page as soon as control-api accepts the run (202). The tool runner records
  the run moments later, in its first activity. On a stack whose runner had just restarted, the page asked first,
  said "No such run" and never asked again. T-04 now adds the time it asked (`?requested=<ms>`). For two minutes
  after that, T-05 shows "Starting the run" and refreshes until the run is there; after that, or without it, a run
  that does not exist is still "No such run".
- **Connector names.** T-01 spelt a connector it did not know from its ID ("Square Pos"). Every connector a released
  manifest names now has its maker's spelling.
- **A proposal without records.** A proposal that names no record of its entity said "For 0 party records". It now
  says nothing about records.

## Consequences
- A change anywhere on the path from upload to chart (mapping, load, DRP, assessment, activation, entitlement,
  runner, sandbox, renderer) fails a browser test, with the failing page's screenshot and trace.
- T-05's look is now tested. A change to a renderer, a font or a colour must re-record its snapshot.
- CI's stack is always fresh. A second run on the same stack skips the staff steps and needs the tools the first
  run published.
- On a fresh stack on the build server the journey takes about 2 minutes (3.3 with phases 0 and 2). Most of it is
  the two contract tests in the sandbox.
