# ADR-0104: The sandbox-minute quota and its alerts
- Status: Accepted (P3-T7d2). Builds on ADR-0088 (`ToolRunWorkflow`), ADR-0094 (entitlements and `sandbox_usage`)
  and ADR-0011 (operator values are panel settings)
- Date: 2026-12-16
- Spec references: §15 ("Cost guards: per-tenant quotas (... sandbox minutes) enforced by the entitlement service;
  alert at 80%"); Phase 3 plan P3-T7d

## Context
Since P3-T6b the tool runner adds a row to `sandbox_usage` for each attempt that ran in a sandbox (its seconds), and
the toolkit listing shows the month's minutes (ADR-0094). Nothing limited them: ADR-0094 left the `minutes_spent`
reason to this task. SPEC §15 asks for a per-tenant quota of sandbox minutes, enforced by the entitlement service,
with an alert at 80%. Plans and their limits come with billing in P8.

## Decision

### 1. One quota from the panel
`engine_bay.sandbox_minutes_month` (default 3000, 0 to 1,000,000): the sandbox minutes each organisation's runs may
use in a calendar month (UTC). Until P8 brings plans, every organisation has the same quota. 0 refuses every run,
as `fuel_lines.llm_monthly_budget_usd` 0 stops model calls. The month's use is the sum of `sandbox_usage.seconds`
whose `ended_at` falls in the month, summed by Postgres (index `sandbox_usage_by_month`). The quota counts the time
an attempt ran, as the launcher measured it, not the time it waited.

### 2. Enforced by the entitlement check
`Entitlements.can_run` gains the reason `minutes_spent`. Once the toolkit allows a run (`not_activated`, `paused` and
`outside_pin` come first), the month's seconds are compared with the quota: at or above it, the run is refused. The
comparison is read on every check, never from the 60-second cache: usage changes with every run, not with the
toolkit, and an activation change is the only thing that clears the cache. One indexed sum per check costs little.

Both checks apply it as they do the other reasons: the runs route answers 409 `not-entitled` with `reason:
minutes_spent`, and `tools.prepare` records a run that got past it (started before the quota was reached, or a
scheduled firing) `failed` with `entitlement_minutes_spent`. A run already going is never stopped, so a month may end
a little above its quota; its attempts after the first are not checked again either (one run, one decision).

### 3. The alerts: at 80% and at 100%, once each a month
`ToolRunWorkflow`, after its last attempt (or after abandoning one), runs `toolkit.sandbox_minutes` on queue
`control`: only the control worker reads memberships and writes notifications. The activity sums the month's
seconds; at 80% of the quota it sends `toolkit.minutes_alert`, at 100% `toolkit.minutes_spent`, both through
`notifications.notify` (in-app and e-mail, each person's preferences apply) with a link to `/toolkit/mine`. The
people told are the organisation's active members whose role holds `tools:manage` in the RBAC policy (owner and admin
today), read from the policy rather than named.

Each alert goes out once a month. `sandbox_alert` (Control migration 0018: organisation, month, level, minutes,
quota, when; primary key on the first three; RLS by organisation; `dcs_control_app` may select and insert) is written
in the same transaction as the notifications, with `ON CONFLICT DO NOTHING`; only a row the insert added is notified.
Two runs that end together cannot both send it: the second insert waits for the first transaction and then adds
nothing. A month that goes straight past its quota stores both rows and sends only `spent`. If the transaction
fails, both the row and the notifications roll back and the activity's retry sends them; an e-mail sent before a
failed commit may then go twice, which is better than never.

The workflow waits for the check at most 5 minutes (`MINUTES_WAIT`, the control worker's queue included; three
tries) and never fails a run because of it: the run's state is already kept, and a check that fails is logged by the
workflow and caught up by the next run's. A run that never prepared (`invalid_params`, refused, over the caps) used no
sandbox and is not checked. Runs that started before this change keep their old ending (`workflow.patched`).

### 4. What the toolkit listing and T-04 show
`GET /v1/toolkit/activations` gains `sandbox_minutes_quota` beside `sandbox_minutes_month`. T-04 (P3-T7d3) shows
the month's use against it ("2.5 of 3000 sandbox minutes used this month (UTC)"), a warning from 80% and, once all
are used, that new runs, scheduled ones too, are refused until the month ends. T-05 words the failure
`entitlement_minutes_spent`.

## Consequences
- An organisation that uses its minutes stops running tools until the month ends, scheduled runs included (they
  fail `entitlement_minutes_spent`, visible in their history). Raising the panel value lets runs start again at once.
- The alerts' wording names the minutes and the quota, which are not personal data.
- The check costs one indexed sum per run started and one per run ended.

## Alternatives considered
- **Caching the minutes with the toolkit's decision:** up to 60 seconds of runs past the quota, and the generation
  would have to change on every run. Rejected: the sum is cheap.
- **Alerting from the tool runner:** its Control DB login reads the organisation's toolkit and writes usage only; it
  would need memberships, users and notifications. Rejected: the control worker already has them.
- **A periodic job over every organisation:** an alert up to a period late, and work for organisations that ran
  nothing. Rejected: the run that crosses a threshold is the moment to tell.
- **Stopping a run that crosses the quota:** a half-done result helps nobody and the minutes are already spent.
  Rejected.
