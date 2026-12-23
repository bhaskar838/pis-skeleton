# ADR-0151: Phase 4's remaining panel settings: token times, syncs at once, run-file retention
- Status: Accepted (P4-T14a). Builds on ADR-0011 (operator values are panel settings), ADR-0123 (the token
  lifecycle), ADR-0125 (sync schedules), ADR-0102 (a run's files), ADR-0127 (webhooks)
- Date: 2026-12-23
- Spec references: §5.5, §5.11, §7.5; Phase 4 plan §2 and question 8 (P4-Q8); acceptance criterion 6

## Context
Plan §2 listed the panel settings Phase 4 adds, and the founder approved P4-Q8 (tool-run files kept 365 days by
default, a panel setting). Checking acceptance criterion 6 before the gate found that the tasks had built the
schedule, freshness, webhook, catalog and normalisation settings, but not these:

* when an OAuth token is refreshed (10 minutes before expiry) and probed (every 5 minutes): constants in
  `TokenWorkflow`;
* the most syncs an organisation runs at once (2): not enforced at all, beyond one sync per source;
* how long a tool run's files are kept: never deleted (ADR-0102 left it to P4);
* the largest Bronze part, and the backfill look-back.

## Decision
1. **Token times** (Wheels): `wheels.token_refresh_minutes` (default 10, 2 to 60) and `wheels.token_probe_minutes`
   (default 5, 1 to 60). The acquire worker's `acquire.refresh_token` and `acquire.probe_token` read them and answer
   them with their results (`ahead_minutes`, `probe_minutes`); `TokenWorkflow` schedules its next refresh and probe
   by the latest answer, so a change on the panel holds from the next refresh or probe, with no workflow restarted
   and nothing read by the workflow itself (it stays deterministic). Acceptance 4 ("a revoked token found within 5
   minutes") holds at the default; the help text says the probe interval is that bound.
2. **Syncs at once** (Wheels): `wheels.max_concurrent_syncs` (default 2, 1 to 20) counts an organisation's API syncs
   running, or queued and still to start (`source_schedules.syncs_under_way`, under a transaction-level advisory lock
   on the organisation, so two requests for different sources never both take the last place; file uploads are not
   counted). Beyond it: the sync route answers 409 `syncs-busy` (S-08 shows the API's words), a schedule's firing is
   skipped (`org_busy`; its next turn tries again), and webhooks wait as they wait for the source's own sync.
3. **Run-file retention** (Engine bay): `engine_bay.run_file_days` (default 365, 1 to 3650). `RunFilesWorkflow`,
   started daily at 03:30 UTC by a Temporal Schedule on the control worker, deletes every version of a run file
   (`tenants/<t>/exports/tool-runs/`) written before the cut, tenant by tenant. The run, its insights, figures and the
   file's row stay; data-api answers 404 for a download whose copy is gone. P4-Q8 said "an S3 lifecycle rule". A rule
   cannot read the panel: the control plane would have to rewrite the bucket's lifecycle configuration, which the
   infrastructure code owns from P9 (ADR-0031, ADR-0127), at every change. The daily sweep keeps the value on the
   panel and works in dev, where there are no lifecycle rules.
4. **Not panel settings**, recorded so criterion 6 is read the same way later:
   * **Bronze part size** (`ROWS_PER_PART`, a million rows): part of the Bronze layout the API writer shares with
     the file parsers (ADR-0022, `tests/connector_bronze` keeps the two equal), not an operator's choice. A byte cap
     was not built.
   * **Backfill look-back:** what a first sync reads is each connector's own (its `START_SETTING`, the owner's date,
     such as Razorpay's "Read data from"; otherwise the vendor's whole history, or what a report API keeps). No
     operator default was introduced, so there is no value to move to the panel.

## Consequences
* The panel's Wheels page gains three values and Engine bay one; each change is audited like any panel value.
* `TokenWorkflow`'s results carry two more fields with defaults, so histories recorded before replay unchanged.
* A busy organisation's scheduled syncs can fall a turn behind; the freshness sweep (ADR-0125) shows when that makes
  a source stale.
* A run file older than the panel's days cannot be downloaded again; the run can be run again.
