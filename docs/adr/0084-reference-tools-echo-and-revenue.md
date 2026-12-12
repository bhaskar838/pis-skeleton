# ADR-0084: The first reference tools, ref.echo and ref.revenue_by_month, and their images
- Status: Accepted (P3-T4a). Builds on ADR-0083 (the Tool SDK and the tool base image) and ADR-0082 (ERI v1)
- Date: 2026-12-12
- Spec references: §7.7 (the reference tools), §7.5 (the sandbox), §0 rule 2 (no Intelligence Engine here); Phase 3
  plan D12, question 2, P3-T4a

## Context
§7.7's reference tools are the test motor: deliberately trivial tools that prove the socket works, built the way an
engine team builds a tool. Milestone A needs two: `ref.echo`, which reads no view and so tests the request, params,
DRP snapshot and result path on its own, and `ref.revenue_by_month`, which reads the tenant database and draws the
first chart in T-05. The Northwind corpus has payments and no invoices (Phase 3 question 2).

## Decision

### 1. One package, one manifest per tool, one image per tool
`engine/reference_tools` is a workspace package, `ref_tools`, with a module per tool (`ref_tools.echo`) and its
manifest in `ref_tools/manifests/<tool id>.json`. It depends on the Tool SDK only; the import-linter contract of
ADR-0083 covers it. It sits in the root's dev dependency group, so tests import it and the services' image does not
carry it. `ref_tools.manifest(id)` loads a manifest through `validate_tool_manifest`.

One `engine/reference_tools/Dockerfile` builds every tool's image from the base image: `--build-arg TOOL=echo` copies
the package, puts that tool's manifest at `/dcs/manifest.json` and sets `DCS_TOOL_MODULE=ref_tools.echo` (ADR-0083
§1). The tag carries the manifest's version.

### 2. ref.echo
Requires nothing (`{"all": []}`), reads no view, emits one narrative: who ran it and how, its params (defaults filled
in) as an indented code block a value cannot leave, and a DRP summary of names and row counts only. Manual runs only
(`schedule_default` null), 60 s, no retries.

### 3. ref.revenue_by_month reads invoices, or payments received
It sums `total_base_minor` of invoices that count as revenue (status not draft, void or cancelled; no status counts)
by the month of `issued_on`. With no such invoice it sums `amount_base_minor` of payments received (`direction`
received or unset) and captured (or partially refunded, or with no status), by the month of `paid_at` in the
organisation's time zone, and titles the result "Money received by month". Amounts are in the base currency
(ADR-0058); the unit is `<locale currency>_minor`. The window is `months` calendar months (default 12, 1 to 60)
ending with the latest month that has any, a month without any being 0. It emits a total, the latest month with its
change on the month before (left out when that month was 0), and the timeseries. With neither it raises
`InsufficientData` (exit code 10).

Its requirements are therefore `any` of `entities.invoice.history.months ≥ 1` and `entities.payment.history.months ≥
1`, its reads `engine_api_v1.invoice` and `engine_api_v1.payment`, and its unlock hints name the connectors that bring
each.

### 4. Checked as the sandbox will run them
Unit tests run each handler in `dcs_tool_sdk.testing.Sandbox`; integration tests run `ref.revenue_by_month` against
Postgres through a login that can read `engine_api_v1` only, and cover the status and direction filters, deleted rows,
the time-zone month boundary and "needs more data". `test_manifests.py` checks every manifest against the contract and
this release's CBM (entities and views from the schema lock) and that its module has a `@run` handler.
`engine/reference_tools/smoke.sh` runs an image as the sandbox will (read-only root, uid 10001, no network, no
capabilities, memory and PID caps, `/dcs/in` read-only); CI builds both images and runs `ref.echo` to a result and
`ref.revenue_by_month` to exit code 20 on bad params (it has no database there; the sandbox launcher, P3-T7a, brings
one).

## Alternatives considered
- **A directory and Dockerfile per tool, outside the workspace**: nine Dockerfiles alike, and tests that would need
  their own path set-up. One package keeps the tests ordinary.
- **Revenue from invoices only**: Northwind's tenant would get no chart in milestone A's journey; the fallback is
  Phase 3 question 2's answer.
- **Months with no revenue left out of the series**: the chart would join months across a gap as if they were
  neighbours.

## Consequences
- The other seven reference tools (P3-T4b) are a module and a manifest each, built by the same Dockerfile.
- The registry (P3-T2a) imports these images by digest and reads `/dcs/manifest.json` from their layers.
