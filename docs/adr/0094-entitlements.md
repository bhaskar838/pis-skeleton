# ADR-0094: Entitlements, their cache and sandbox minutes
- Status: Accepted (P3-T6b)
- Date: 2026-12-15
- Spec references: §7.4, §7.5 (step 1), §15 (cost guards); Phase 3 plan D8, P3-T6; ADR-0087, ADR-0088, ADR-0089,
  ADR-0092, ADR-0093

## Context
ADR-0093 decides what an organisation's toolkit holds: tools, each with a tier, a status and a pinned minor version.
§7.4 asks for `can_run(tenant, tool_id, version) → allow/deny + reason`, checked by the runner before every run and
cached in Redis for 60 seconds. D8 adds that sandbox minutes are counted per tenant. Until now, any imported or
published version could run for any organisation (ADR-0089).

## Decision

### 1. `can_run` and its reasons
`control_api.entitlements.Entitlements.can_run(ctx, tool_id, version)` takes a `TenantContext`. It reads the
organisation's `tool_activation` row for the tool and answers one of:

| Answer | When |
|---|---|
| allow, with the tier and the pin | The activation is `active` and the version is a release of the pinned minor |
| deny `not_activated` | There is no activation |
| deny `paused` | The activation is `paused` |
| deny `outside_pin` | Another minor or major, or a pre-release, which is never in a pin |

- The check does not look at the version's registry status. The runs route and the runner already refuse versions
  that are not `imported` or `published`, and refuse them with a 404 or without a row.
- Spent sandbox minutes are not a reason yet. P3-T7d brings the quota and adds that reason.

### 2. The cache
- Decisions are kept in Redis for the panel's `engine_bay.entitlement_cache_s` seconds (default 60, from 0 to 600;
  0 turns the cache off).
- Keys sit under the tenant's prefix: `t:<tenant>:ent:<generation>:<tool>@<version>`. Each organisation has a
  generation, `t:<tenant>:ent:gen`, which never expires.
- **Forgetting.** After an activation changes and its transaction commits, `forget` increments the generation.
  Later checks use the new generation, so they miss the cache and read the table. A change therefore takes effect at
  once, not after the cache expires. P8's "add-on runnable within 10 s" needs this.
- A check reads the generation before it reads the table. A decision read just before a change is therefore stored
  under the old generation, where no later check looks for it.
- **A cache that cannot be reached is skipped.** The check reads the table and logs a warning with the error's
  type. When `forget` cannot reach Redis, the old decisions expire on their own within the cache's seconds.
- A cached value that is not a decision counts as a miss. Each call to Redis waits at most 0.5 s.
- control-api and the tool runner share Redis (`DCS_REDIS_URL`). Tests and a lone worker use `MemoryCache`.

### 3. Who checks
- **`POST /v1/tools/{tool_id}/runs`** checks before it audits or starts anything. A denial answers 409
  `not-entitled`, with `reason` set to one of the three reasons. It starts no workflow and adds no audit row.
- **The tool runner** checks again in `tools.prepare`. This is the check that counts (§7.5, step 1): a scheduled run
  (P3-T7d) never passes through the route, and a toolkit may change between the route and the run. A run that is
  denied is recorded `failed` with the reason code `entitlement_<reason>`. It never reaches the launcher, and the
  workflow ends there.
- The tool runner's login `dcs_control_tools` gets `SELECT` on `tool_activation` (Control migration 0017). The
  table's RLS scopes the login to one organisation at a time.

### 4. The version a run takes
With no version named, the runs route takes the release the activation pins: the pinned minor's newest published
release, or else its newest imported one (ADR-0093 §5). A tool that is not activated has no pin. Its newest release
stands in, so the entitlement can refuse it with its reason rather than a 404.

This changes ADR-0089 §1 in two ways:
- the newest version overall no longer runs: the pinned minor's newest release does;
- a pre-release named in a request is refused as `outside_pin`, where ADR-0089 let it run.

Pre-release runs come back with P3-T2b's contract tests, which run against a fixture tenant and do not use the
toolkit.

### 5. Sandbox minutes
- `sandbox_usage` (Control migration 0017) holds one row per attempt that ran in a sandbox. Each row has the
  organisation, the run and attempt (the key), the tool and version, the seconds and when it ended.
- The tool runner adds rows and may not change them: `SELECT` and `INSERT` only, with RLS by organisation, and
  `ON CONFLICT DO NOTHING`, so a retried activity adds nothing. control-api may only read them.
- An attempt counts when the launcher reports that the tool exited. The seconds are the launcher's own count, or the
  runner's clock if the exit carries none. An attempt the launcher refused, failed to start or lost counts nothing.
- The row is written after the run's result is kept. If the Control DB cannot be reached, the runner logs
  `sandbox usage not counted` and the run ends as it would have. A count is the cheaper thing to lose.
- `GET /v1/toolkit/activations` gains `sandbox_minutes_month`: the organisation's minutes this calendar month (UTC),
  summed and rounded to one decimal by Postgres.
- The quota, its 80% alert (§15) and the reason `minutes_spent` are P3-T7d's.

### 6. Plans and assessments
The stub plan is panel values only: `engine_bay.primary_tool_cap` and `engine_bay.addons_free`. A change to the cap
already asks every organisation's assessment (ADR-0092 §6). `addons_free` does not change what an assessment says, so
it asks nothing. ADR-0092 §6 left plans to P3-T6; nothing more is needed until P8 brings plan rows.

## Consequences
- A run needs an activation. The reference tools' end-to-end tests, the runs route's tests and the isolation suite
  seed one with `control_api.testing.seed_activation`, which takes the organisation's Control DB as it is.
- A toolkit change takes effect at once in control-api and the runner, as long as Redis is reachable. When it is not,
  the change takes effect within the cache's seconds.
- Sandbox seconds are counted from the first entitled run. P3-T7d can enforce a quota on rows that already exist.
