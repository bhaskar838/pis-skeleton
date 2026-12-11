# ADR-0076: The Model Gateway console (M-11)
- Status: Accepted (P2-T13d1). Builds on ADR-0048 (the gateway, its meter and routes), ADR-0056 (cache and budget)
- Date: 2026-12-11
- Spec references: §9 M-11 (providers, routing rules, prompt versions, cost by tenant and task, error rates), §8.3
  (staff see tenant metadata only); Phase 2 plan P2-T13d

## Context
The gateway meters every call into the Control DB (`llm_call`: task, prompt version, provider, model, region,
attempt, status, tokens, cost, latency, an error code; never prompt or answer text). The panel holds its settings:
the switch, the mapping model, the price table, the monthly budget and the cache lifetime. Staff need one page that
shows how the gateway is set up and what it costs, and where it fails.

## Decision
- **One read route**: `GET /v1/admin/llm?days=N` (1 to 90, default 30), `platform:dashboard:read` (every staff role),
  in its own router (`routers/model_gateway.py`). Reading changes nothing, so it is not audited.
- **What it returns**:
  - the panel's switch, mapping model, monthly budget and cache lifetime;
  - the models DCS may use (`config/llm_models.py`), the selected one marked;
  - for each region that is not disabled, the mapping's route there (model and prices), or the reason it has none,
    from the same `mapping_route` the worker uses: a planned region without a route shows what the panel needs
    before it opens;
  - the window's calls: totals; by task and prompt version (first and last use); by provider, model and region;
    by tenant, the 50 that cost most, each with what it spent this calendar month (UTC), which the budget counts;
  - the 20 most recent calls that did not answer (invalid, refused or a provider error), with the error code.
- **Figures come from Postgres**: counts, sums and `percentile_disc` latencies (p50, p95) over the meter's rows. The
  console only formats them and compares a month's spend with the budget.
- **Prompt versions are the ones calls used.** control-api never imports the gateway (ADR-0048), so a released
  prompt file that no call has used yet does not show.
- **The page**: `apps/admin` `/llm` under Fuel lines, with 7, 30 and 90-day windows; tenants link to M-03.

## Consequences
- The by-tenant list shows names, tenant IDs and figures: tenant metadata, as M-02 does.
- A month's spend is summed per page view; at P2's volumes that is one indexed scan of `llm_call` per tenant shown.
  A rollup table comes when the meter grows enough to need one.
- The provider a worker uses (`DCS_LLM_PROVIDER`) is the worker's setting, not the panel's; the page shows the
  providers the meter recorded.
