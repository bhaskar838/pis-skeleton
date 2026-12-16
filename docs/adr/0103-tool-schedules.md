# ADR-0103: A Temporal Schedule per activation
- Status: Accepted (P3-T7d1; §5 P3-T7d3). Builds on ADR-0088 (`ToolRunWorkflow`), ADR-0092 (signal-with-start for requests that
  must not be lost), ADR-0093 (activations and their pin), ADR-0094 (entitlements) and ADR-0098 (pausing)
- Date: 2026-12-15
- Spec references: §7.5 ("Scheduler/UI ──► ToolRunWorkflow"), §9.2 T-04, §12 (workflow IDs); Phase 3 plan D11 and
  P3-T7d

## Context
A tool's manifest names a `schedule_default` (a five-field cron, or null for manual runs only). Plan D11 says each
activation gets a Temporal Schedule, editable in T-04 and paused and resumed with the tool, with tenant-scoped IDs.
Until now a tool ran only when someone started it, and T-04 showed the default schedule in words with a note that
scheduled runs were not on yet (ADR-0099).

P3-T7d is split: d1 the schedules (this ADR), d2 the sandbox-minute quota and its 80% alert, d3 T-04's schedule
editor and the quota on the page.

## Decision

### 1. What an activation's schedule is
`tool_activation.schedule` (a column since migration 0016, unused until now) keeps what the organisation chose:

| Stored | Kind | What runs |
|---|---|---|
| null | `default` | the `schedule_default` of the release that runs; a new release may change it |
| `{"cron": "<five fields>"}` | `custom` | the organisation's cron |
| `{"cron": null}` | `off` | nothing; the tool runs when someone starts it |

The cron is read in the organisation's time zone (its business profile's `timezone`, else UTC). A schedule is paused
while the tool is. Nothing runs on a schedule when:
- the pinned minor has no release left;
- the organisation is not active;
- the release needs parameters a scheduled run cannot give: a run with `{}` breaks its `params_schema`
  (`blocked: needs_params`); scheduled runs always take the tool's default parameters;
- the default cron is outside the fields' ranges (`blocked: invalid_cron`). The manifest's pattern allows any digits,
  and Temporal would refuse the schedule.

The cron rules (`schedules.cron_problem`) are the manifest's five numeric fields, each a number, a range, a list,
`*` or a step, within its range: minute 0 to 59, hour 0 to 23, day 1 to 31, month 1 to 12, weekday 0 to 6. No names
and no `L` or `#`. An organisation's own cron also runs **at most once an hour**: its minute is one number. A
tool's default is reviewed when staff import it, so it is not held to that rule.

### 2. The API
- `GET /v1/toolkit/activations` gives each tool a `schedule`: `kind`, the `cron` that runs (null: none), `timezone`
  and `blocked`. `schedule_default` stays.
- `PATCH /v1/toolkit/activations/{tool_id}` (`tools:manage`) takes `status`, `schedule` (`{"kind": "default"}`,
  `{"kind": "custom", "cron": "…"}` or `{"kind": "off"}`) or both. An empty body is refused, as before. A cron that
  breaks the rules is refused with the rule in words (422). A change is audited as `tool.schedule_changed` with the
  previous and new choice, next to `tool.paused` and `tool.resumed`. The body is now `ActivationChange` (it was
  `ActivationStatusIn`); a body with `status` alone means what it meant.

### 3. Temporal keeps the schedules; one workflow keeps them in step
The Schedule's ID is `tool-run:<tenant>:<tool ID>`. Each firing starts `ScheduledToolRunWorkflow` on queue `tools`
with workflow ID `wf:tool-schedule:<tenant>:<tool ID>` (Temporal adds the firing's time). The overlap policy is
`SKIP` and the catch-up window 10 minutes: a firing missed for longer (Temporal or the runner down) is not run late.

A route never writes to Temporal in its transaction. `ToolSchedulesWorkflow` (queue `control`) reads the toolkit and
makes Temporal match it:
- one per tenant, `wf:tool-schedules:<tenant>:toolkit`;
- one for everyone, `wf:tool-schedules:all:toolkit`.

Its activity, `toolkit.sync_schedules`, creates, updates, pauses, unpauses or deletes each activation's Schedule, and
is idempotent. It is asked by signal-with-start, as an assessment is (ADR-0092), so a request that arrives while it
runs makes one more round. It is asked after a commit by:
- activating a tool (new, re-pinned or resumed);
- `PATCH` changing anything;
- a profile edit that changes the time zone;
- a tool version imported (everyone's: a new release may change a default).

A request that cannot reach Temporal is logged, and the change stands. The control worker asks for everyone's sync
each time it starts, which catches such a change up. Retrying until Temporal answers is safe, because the toolkit
says what the schedules must be.

### 4. A firing
`ScheduledToolRunWorkflow` asks `tools.scheduled` (the tool runner, through its Control DB login) which release runs
now: the pinned minor's newest published release, else its newest imported one. The answer is empty when the tool is
paused, not in the toolkit, or has no release. It then runs that release as a child `ToolRunWorkflow`, under a new
run ID (`run_` and the workflow's own deterministic UUID) and workflow ID `wf:tool-run:<tenant>:<run ID>`, with
`params: {}` and `trigger_type` and `triggered_by` both `schedule`. It waits for the run, so `SKIP` also skips a
firing while the last scheduled run still goes on. The child is abandoned, not ended, if its parent is terminated.

Everything else a run needs is checked by `tools.prepare`, as for a run someone started: the entitlement, the
parameters and the panel's caps. A refused run is recorded with its reason. A scheduled run is not audited: the
schedule's choice was.

### 5. T-04 (P3-T7d3)
Each card says the schedule that runs in words, in the organisation's time zone, and whose it is ("the tool's own
schedule", "your schedule"), "Paused with the tool" while it is, or why scheduled runs wait (`needs_params`,
`invalid_cron`). This replaces ADR-0099's interim "once scheduled runs are switched on" wording.

People who manage tools get "Schedule…", a form with three choices: the tool's own schedule (its cron in words, or
none), mine, or no scheduled runs. Mine is built from how it repeats: every day, every weekday, every week on a day,
every month on a day (a month without it has no run), each at a time of day, or every hour at a minute past; or a
cron typed in full. A cron the form builds is shown in words before it is saved. `lib/mytools.ts` checks it with the
API's rules (`cronProblem`, the same words as `cron_problem`) before asking, and the server action sends only the
three shapes; the route checks again and its refusal is shown as it words it. An organisation's cron the form can
build opens as built; any other opens as a cron.

## Consequences
- The reference tools with defaults (revenue and customers daily at 06:00, data health and top products on
  Mondays) run on their own once activated, in the organisation's time zone.
- Sandbox minutes grow without anyone starting a run. P3-T7d2 brings the quota that bounds them.
- The control worker needs its Temporal client in an activity, as the assessment's `ask_everyone` already does.
- A paused tool's schedule shows as paused in Temporal's UI.
- Tests use `control_api.testing.FakeSchedules` in place of Temporal's schedules. The time-skipping test server runs
  `ScheduledToolRunWorkflow` itself.

## Alternatives considered
- **Write the Schedule in the route's transaction**: Temporal and the Control DB cannot commit together. A lost
  write would leave a tool running on an old schedule until someone changed it again.
- **Cron in a worker** (plan D11's rejected option): another clock to keep alive. Temporal Schedules already keep
  missed firings, pausing and the time zone.
- **Start `ToolRunWorkflow` straight from the Schedule**: a Schedule's arguments are fixed, but each run needs its
  own run ID and the release that runs at that moment.
- **Scheduled runs with parameters of their own**: T-04 would need a second form per tool. A tool that needs
  parameters is shown as such and runs when started.
