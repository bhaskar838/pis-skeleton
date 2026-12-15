# ADR-0098: Pausing a tool, and what T-04 needs to run one
- Status: Accepted (P3-T9c1)
- Date: 2026-12-15
- Spec references: §7.4, §9.2 T-04; Phase 3 plan P3-T9c, P3-T7d; ADR-0089, ADR-0093, ADR-0094

## Context
T-04 ("my tools") lists the tools in the toolkit with their schedule and last run, and lets a person run one now,
with a parameters form drawn from its `params_schema`, or pause it. An activation already has the status `paused`,
which entitlements refuse (ADR-0094), but nothing could set it. The toolkit listing named the version that runs, but
not its parameters or its schedule.

## Decision

### 1. Pausing and resuming
- `PATCH /v1/toolkit/activations/{tool_id}` with `{"status": "paused"}` or `{"status": "active"}` needs
  `tools:manage`, like activating (ADR-0093 §7). It answers 200 with the activation. Asking for the status the tool
  has already changes nothing and audits nothing.
- A change is audited in the organisation's chain as `tool.paused` or `tool.resumed`, with the previous status,
  the tier and the pin. After it commits, the route forgets the organisation's cached entitlements, so a paused
  tool's runs are refused at once with the reason `paused` (ADR-0094 §2).
- The change takes the same per-organisation lock as activating.
- A paused primary tool keeps its place in the plan's cap (ADR-0093 §3). Resuming therefore checks neither the cap
  nor the recommendation, nor whether add-ons are still free: the tool never left the toolkit.
- A tool not in the toolkit is a 404. `ended`, which would free a primary place, is still P3-Q9.
- Re-activating a paused tool through `POST /v1/toolkit/activate` resumes it as before (ADR-0093 §6). That route
  checks the latest recommendation; the PATCH does not.

### 2. What the listing carries for T-04
- Each activation in `GET /v1/toolkit/activations` now has the `params_schema` and `schedule_default` of the version
  that runs (the pinned minor's newest release, ADR-0094 §4). A tool with no release left in its minor has `{}` and
  null.
- The schema is the tool's own words, so T-04 shows its titles and descriptions as text only. The runs route still
  checks the parameters (ADR-0089); the form only helps.
- `schedule_default` is shown as the schedule. Scheduled runs come with P3-T7d (a Temporal Schedule per activation,
  edited, paused and resumed with it). Until then T-04 says that runs start only when someone starts them.

## Consequences
- The isolation suite attacks the PATCH as a tenant route.
- When P3-T7d adds schedules, pausing also pauses the tool's schedule.
