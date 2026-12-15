# ADR-0100: The other seven reference tools, and the failure paths they prove
- Status: Accepted (P3-T4b). Builds on ADR-0084 (the first two reference tools), ADR-0088 (the tool runner) and
  ADR-0082 (ERI v1)
- Date: 2026-12-15
- Spec references: §7.7 (the reference tools), §13 Phase 3 (failure-path tests), §0 rule 2 (no Intelligence Engine
  here); Phase 3 plan P3-T4b, question 2

## Context
§7.7 lists nine reference tools. Milestone A built `ref.echo` and `ref.revenue_by_month` (ADR-0084). The other seven
complete the test motor: three that read data (`ref.data_health`, `ref.customer_count`, `ref.top_products`), three
that exist to fail (`ref.fail`, `ref.slow`, `ref.insufficient`) and one that proposes an action (`ref.action`). The
tool runner already decides what each kind of ending means (ADR-0088: reason codes, which are retried); what was
missing is a real tool that ends each way, run through the real launcher.

## Decision

### 1. Same package, same image recipe
Each tool is a module in `ref_tools` with its manifest in `ref_tools/manifests/`, built by the one Dockerfile with
`--build-arg TOOL=<name>` (ADR-0084 §1). `scripts/push_tools.sh` already builds every manifest it finds, so `make
tools` and the end-to-end tests now push nine images. All are version 0.1.0.

### 2. The three that read data
- **`ref.data_health`** reads no view: the run's DRP snapshot (ADR-0070) already holds coverage as counts and shares.
  A kpi_group (kinds of data with records, records, areas ready, the average share of commonly needed fields filled
  in) and a table with a row per kind of data (records, months of history, fields filled in, amounts in the base
  currency, hours since the latest). Without a snapshot it needs more data. It requires `tps_version` to exist,
  which every DRP has, so an organisation without one sees it Locked, needing "a loaded dataset": the assessment's
  words (ADR-0091) now name the DRP's own fields that way instead of "more data". Weekly by default.
- **`ref.customer_count`** reads `engine_api_v1.party`: parties that are not only vendors, new in the month of
  `first_seen_at`, else `src_created_at`, in the organisation's time zone, over a window of calendar months as
  `ref.revenue_by_month` draws one. Parties with neither date are left out and the summary says how many. It needs
  `entities.party.rows ≥ 10`, is core for every industry and gains relevance from a subscription revenue model, so it
  is primary for a subscription business such as Northwind Fitness (§13's demo).
- **`ref.top_products`** reads `engine_api_v1.order_line` and `.product`: `total_base_minor` and `quantity` summed by
  product (shown by name, else code), else by the line's SKU, largest first, `top` of them (default 10). The table
  keeps money in minor units and links each product to its record; the bar chart shows major units of the base
  currency, from ISO 4217's minor units in the tool (two for any currency it does not list). It needs
  `entities.order_line.rows ≥ 100`, so a business without sales lines sees it Locked with connectors to bring them
  (§13's demo: "connect your POS / sales data"). Core for retail, food and trade.

Like `ref.revenue_by_month`, each shows the tenant's rows only as sums, counts and the CBM's own names; the only
tenant strings shown are product names, codes and SKUs, which a top-products table exists to show.

### 3. The three that fail
- **`ref.fail`** raises on every attempt: the SDK logs the exception's type and place (never its message) and exits 1,
  the runner's `tool_error`, retried. Its manifest asks for two retries, within the panel's cap, so a run makes three
  attempts and ends `failed`.
- **`ref.slow`** sleeps until a minute past the request's deadline. Its manifest's timeout is 5 s, so the launcher
  kills it and the run ends `timed_out` (never retried).
- **`ref.insufficient`** raises `InsufficientData` with a fixed message: exit code 10, `needs_data`, the message kept.

They declare no outputs (`outputs: []`), require nothing and have relevance 0: the assessment never offers them, and
tests put them in a toolkit directly.

### 4. ref.action
It reads no view and proposes one example action on no records, at the governance level of its `level` parameter
(default 2, 0 to 4, so level 4's two approvers can be tried in P3-T8c), with a narrative and the proposal's block. Its
relevance is 0.4 with no requirement, so it is offered as an add-on and §13's demo can activate it.

### 5. Tested at three levels
- Unit tests run each handler in the SDK's `Sandbox`; the integration tests of `ref.customer_count` and
  `ref.top_products` run them on Postgres through a login that reads `engine_api_v1` only (a shared `tenant_db`
  fixture in the package's `conftest.py`), covering vendors, old versions, deleted rows, the time-zone month boundary,
  products without names and lines without a product.
- `tool_runner`'s `test_runs_docker.py` runs them through the real launcher on Docker: `ref.fail` makes three
  attempts, each `tool_error` and each with its sandbox seconds counted, then the run is `failed`; `ref.slow` is
  `timed_out` after its first attempt; `ref.insufficient` is `needs_data` with its message; `ref.action`'s proposal is
  stored open; `ref.data_health` without a DRP needs data; `ref.customer_count` and `ref.top_products` read seeded
  core rows; params outside the schema are refused before any sandbox. Nothing is left after any of them.
- CI builds all nine images and runs eight of them as the sandbox will (`smoke.sh`), each to its expected exit code;
  `ref.slow` would sleep until its deadline there, so its timeout is proven by the end-to-end test only.

## Consequences
- The assessment offers `ref.data_health`, `ref.customer_count`, `ref.top_products` and `ref.action` wherever the
  reference tools are imported (dev, CI, the build server). Staging and production never import them.
- `ref.customer_count` is primary for Northwind only when its DRP says it has a subscription revenue model and enough
  parties: P3-T4c makes Northwind's data say so.
- The T-05 renderers for kpi_group, table and action proposals come with P3-T8b; until then the run page
  says those blocks come later.

## Alternatives considered
- **`ref.slow` sleeping a fixed hour**: a deployment with a longer timeout in its manifest would wait an hour for
  nothing; sleeping past the deadline the run was given always ends at the timeout.
- **`ref.action` proposing on real records** (the newest parties): §7.7 says it requires nothing, and a proposal with
  targets would need data; what it proves is the path to the approval screen, which no target changes.
- **Money in the bar chart in minor units**: bars in paise read as a hundred times the sales. The table, which T-05
  formats as money, keeps the minor units.
