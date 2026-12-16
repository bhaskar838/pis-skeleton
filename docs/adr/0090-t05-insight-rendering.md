# ADR-0090: T-05, a tool run's page, and the first insight renderers
- Status: Accepted (P3-T8a2). §2's other block types and evidence: ADR-0105 (P3-T8b1)
- Date: 2026-12-13
- Spec references: §7.6, §9.2 T-05; Phase 3 plan D10, P3-T8a

## Context
Runs and their results can now be started and read (ADR-0089). T-05 (`/toolkit/tools/[toolId]/runs/[runId]`) is the
engine's output slot: it shows what a tool found. A tool's InsightResult has passed the contract (ADR-0082), but it
is still a tool's output. Every string in it is the tool's, and its charts are specs that a library turns into
drawing code. The app's production CSP has no `unsafe-eval`.

## Decision

### 1. The page
- The page needs `insights:read`. It reads `GET /v1/results/runs/{id}` and, for people with `tools:run`, the tool's
  last ten runs.
- An ID that is not a tool's or a run's shape is a 404. So is a run of another tool than the one in the address.
- While a run is queued or running, the page refreshes every three seconds (no run events exist yet).
- The side column has the run's status in words, its progress, the reason for a failure, the tool's message when it
  needs data, the run's facts and parameters, and the tool's other runs.
- The main column has the insights, then the files and proposals the run kept. Downloads (P3-T7c) and decisions
  (P3-T9) come later, and the page says so.
- A reason code is explained in the app's own words (`lib/toolkit.ts`). The tool's own messages are shown as quoted
  text beside them.

### 2. The renderers (`components/insights/`, plan D10)
- **kpi**: the figure is formatted in its unit, never computed. Money is in minor units of the unit's currency. A
  delta is a chip whose colour says whether its direction is good (`good: down` for churn).
- **timeseries**: a line through the same chart renderer, in major units. The figures are also listed in a table
  for anyone who cannot see the chart.
- **chart**: the tool's spec gets its inline `data.values` and nothing else, without `$schema`, at the container's
  width. vega-embed draws it:
  - as SVG, with no export menu;
  - with `ast: true` and `vega-interpreter`, so no expression becomes code and the CSP stays as it is;
  - with a loader that refuses every load, sanitise and fetch.
  The library loads in the browser only, when a chart is on the page. vega-canvas's optional node-canvas
  package is aliased away in `next.config.ts`: nothing here draws on a canvas.
- **narrative**: CommonMark through react-markdown, with raw HTML skipped and rehype-sanitize on top. Images are
  dropped. A link stays a link only when it is a path in the app; otherwise its words stay, as plain text.
- **other block types**: a notice says that part of the insight is shown in a later release (P3-T8b).
- `percent` and `ratio` are read as shares, as `delta` is: 0.125 is shown as 12.5 % (P3-Q7).

### 3. Packages
vega 6, vega-lite 6, vega-embed 7 and vega-interpreter 2 (BSD-3), react-markdown 10 and rehype-sanitize 6 (MIT). The
specs are Vega-Lite 5's subset, which Vega-Lite 6 compiles unchanged.

## Alternatives considered
- **Recharts or a hand-written SVG per block.** The contract's charts are Vega-Lite specs. Re-implementing them
  would draw a different chart from the one the tool's author saw.
- **Vega with its default expression code generator.** It needs `unsafe-eval` in the CSP for every page.
- **Rendering the narrative's HTML after sanitising it.** The contract says the UI drops raw HTML. Skipping it is
  simpler and loses nothing a tool may rely on.

## Consequences
- The page's chart, Markdown and status code is what P3-T8b extends with the other block types, evidence links to D-07
  and visual regression snapshots.
- The toolkit's other pages (T-01 to T-04, milestone B) link here. Until then a run's page is reached by its address.
