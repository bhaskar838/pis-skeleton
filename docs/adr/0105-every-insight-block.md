# ADR-0105: Every insight block, and evidence links to D-07
- Status: Accepted (P3-T8b1). Extends ADR-0090 (T-05 and the first renderers); visual regression snapshots are
  P3-T8b2's. The proposal card's decisions and controls: ADR-0106 (P3-T8c1)
- Date: 2026-12-16
- Spec references: §7.6 (InsightResult), §9.2 T-05 and D-07; Phase 3 plan D10, P3-T8b

## Context
ADR-0090 gave T-05 renderers for `kpi`, `timeseries`, `chart` and `narrative`. For every other block type, T-05
showed a notice. The contract (`contracts/insight_result.v1.json`) has seven more: `kpi_group`, `table`,
`segment_list`, `forecast`, `anomaly_list`, `recommendation` and `action_proposal`. An insight's `evidence` also
names the core records it rests on, and nothing showed it. The same rules apply as in ADR-0090: every string comes
from a tool, specs become charts through one renderer, and the CSP has no `unsafe-eval`.

## Decision

### 1. One renderer per type, in one module
`components/insights/blocks.tsx` holds a renderer for each block type except `narrative`, which stays in its own
module with react-markdown. `insight-view.tsx` chooses a renderer by `type`. A type it does not know still says "This
part of the insight (*type*) cannot be shown.", and T-05 says when a whole insight could not be read. Types, type
guards and every helper that turns a block into words, links or a spec live in `lib/insights.ts` and are tested
there.

- **kpi_group**: a titled group of the `kpi` card, each value with its own unit and delta.
- **table**: columns by `kind`.
  - `number`, `money` (minor units of the column's currency) and `percent` are formatted like any figure and
    right-aligned.
  - `text` and `date` are shown as written.
  - `record` links to the record's page in D-07, but only when the column's `entity` has the shape of a CBM name and
    the cell holds a UUID. Anything else stays text.
  - When `total_rows` is larger than the rows sent, the table says "Showing 20 of 1,240 rows".
- **segment_list**: each segment's name, size and share, its description and its metrics, as KPIs.
- **forecast**: one Vega-Lite line chart through `VegaChart`.
  - The history, the forecast and the interval's lower and upper bounds are four parts, told apart by colour and
    dash.
  - Its label and the caption name the interval in words ("80% prediction interval").
  - Like `timeseries`, the figures are also in a table under "Show the figures".
- **anomaly_list**: each anomaly's severity (low, medium, high as neutral, warning, danger), its label and date, the
  value against the expected one, and the explanation.
- **recommendation**: title, text, priority (low, medium, high as neutral, primary, warning) and impact, as written.
- **action_proposal**: the block names a proposal by `proposal_id`. The card finds it among the run's kept proposals
  (`action_proposals`, matched by `key`) and shows:
  - the title, the governance level in words, the status and the rationale;
  - up to five target records as D-07 links;
  - the payload as text, each value at most 200 characters, with JSON for values that are not strings;
  - when it expires.

  It has no buttons: approving and rejecting are P3-T8c's (the approval inbox). A block whose proposal was not kept
  says so.

Every string from the tool is a React text node. No renderer reads HTML, and every link is built by the app.

### 2. Evidence: links into D-07
Below its blocks, each insight lists its `evidence`:
- **`ids`**: a label ("12 party records"), then the first ten records as links to `/studio/model/<entity>/<id>`,
  then "and 2 more".
- **`filter`**: shown in words ("issued at at least 2024-12-01"). The words link to D-07's entity page with the same
  filter (`?filter=issued_at:ge:2024-12-01`) when D-07 can apply every condition: `eq`, `ne`, `gt`, `gte`, `lt` and
  `lte` map to D-07's operators. `in`, or a list value, has no D-07 equivalent, so it stays words only.

The entity must match D-07's name pattern and every ID must be a UUID, or there is no link. D-07 checks names and
values against the CBM again, so a link can never reach anything a person could not open by hand.

### 3. Tests now; visual snapshots with the end-to-end journey (P3-T8b2)
- `components/insight-blocks.test.tsx` renders every block type from the contract's own example
  (`contracts/examples/insight_result.v1.json`, which uses all eleven). It checks the words, figures, links and
  sample notes each renderer draws, and that a tool's markup stays text.
- `lib/insights.test.ts` covers the helpers.
- `VegaChart` keeps its own tests (ADR-0090). The block tests record the spec each block asks it to draw.

The plan's visual regression snapshots are split off as **P3-T8b2**, built with P3-T16. A snapshot needs:
- a real browser;
- the fonts the app ships;
- a run whose result is the contract's example, which means a tenant, a tool and a kept result.

P3-T16's Playwright journey (fresh tenant to revenue chart) builds that. Its fixture tool, emitting the example,
gives T-05 one page with every block, snapshotted per platform. Building that harness twice is not worth a week of
the snapshots alone.

## Consequences
- T-05 now shows every block a tool may emit. The "shown in a later release" notice of ADR-0090 is gone.
- Until P3-T8b2, a renderer's look can change without a test failing. Its words, figures and links cannot.
- Proposals are visible but cannot be decided until P3-T8c.

## Alternatives considered
- **A table component with sorting and paging.** A tool sends at most what it chose to show, and `total_rows` says
  when that is a sample. A table that sorted only a sample would mislead. D-07 is where records are explored.
- **Drawing the forecast's interval as a shaded band.** It needs a layered spec, with `area` under `line`. The
  contract's chart subset has single views only (no `layer`), and the app's own specs keep to what a tool's may
  be. Dashed bounds say the same within the subset.
- **Linking `in` filters by repeating `eq`.** D-07 joins filters with AND, so repeating `eq` would show nothing.
  Words are honest.
