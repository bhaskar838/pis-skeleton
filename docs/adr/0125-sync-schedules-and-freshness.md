# ADR-0125: Sync schedules and freshness of API sources
- Status: Accepted (P4-T6a). Builds on ADR-0103 (a Temporal Schedule per activation, kept in step by a workflow),
  ADR-0117 (`SyncSourceWorkflow`, one sync per source), ADR-0118 (API sources and the sync route), ADR-0123 (a source
  waiting for a sign-in, its managers told once)
- Date: 2026-12-20
- Spec references: §5.11 (per-source schedule, API hourly by default, the plan tier caps the minimum interval; a
  freshness SLO per source shown in S-01, a stale source notifies), §8.1 (Temporal); Phase 4 plan D6

## Context
Until now an API source synced only when someone pressed Sync now. §5.11 asks for a schedule per source (API sources
hourly unless the owner chooses otherwise, never more often than the plan allows) and a freshness SLO: S-01 shows
whether each source's data is as fresh as promised, and a stale source tells someone. Plans and their tiers arrive
with Phase 8. Tools already have schedules (ADR-0103): a Temporal Schedule per activation, kept in step by a workflow
that whatever changes one asks after it commits.

## Decision

### 1. What a source's schedule is
`source.schedule` (a column since migration 0003) holds the owner's choice: null for the panel's default interval,
`{"every_minutes": n}` for an interval of its own, `{"every_minutes": null}` for no scheduled syncs (Sync now still
works). Three panel settings (Wheels): `wheels.api_sync_minutes` (60: §5.11's hourly), `wheels.min_sync_minutes` (60:
the stub plan's floor, one value for everyone until P8 sets it per tier) and `wheels.freshness_factor` (2). No interval
that runs is shorter than the floor: a patch asking for less is refused (422 `invalid-source`,
`/schedule/every_minutes: at least N minutes`), and a stored interval or a default the floor has since risen above runs
at the floor, while the stored choice stays as the owner made it.

`PATCH /v1/sources/{id}` takes `schedule: {kind: default | custom | off, every_minutes}` for API sources only (a file
source's patch is refused by pointer, as its settings are), audited as `source.schedule_changed` with the kind and the
interval. `SourceOut` gains `schedule` (the kind, the interval that runs, the panel's default and floor, whether it is
paused) and `freshness` for API sources; both are null for other channels.

### 2. What Temporal holds
A source with an interval has a Temporal Schedule `sync:<tenant>:<source>`: an interval spec, never a cron, offset
within the interval by a hash of the source's ID so an organisation's sources (and everyone's) do not call their
vendors in the same minute; overlap `SKIP`; a catch-up window of ten minutes; paused exactly while the source is. A
source deleted, not an API source, with its schedule off, or in an organisation that is not active has none. A source
waiting for a sign-in or in `error` keeps its schedule: each firing finds it cannot sync and makes no run.

`SourceSchedulesWorkflow` (queue `control`, one per tenant and one for everyone) makes Temporal match the sources, as
`ToolSchedulesWorkflow` does for tools; it reads deleted API sources too, so their schedules go. It is asked by
signal-with-start after a commit: a new source, a schedule, pause or resume, a withdrawn source, and a change to
either panel interval (for everyone); the control worker asks for everyone at each start, so a change made while
Temporal was out of reach is caught up. The tool schedules' "make it hold this" step is shared (`schedules.keep`).

### 3. A firing
The schedule starts `ScheduledSyncWorkflow` on queue `control`, not the acquire worker's: making a run needs the
organisation, consent and credentials, which the acquire worker's login does not read wholesale. Its activity
`sources.scheduled_sync` applies the sync route's rules without a person (the organisation active, the source an
active API source, consent given, the connector shipped, a credential held, no run under way) and makes a queued run
with trigger `schedule`, or answers why it syncs nothing; nothing is audited, the run is the record. The workflow then
starts `SyncSourceWorkflow` as a child under the source's one sync ID (Temporal adds a firing's time to the ID it
starts, so the schedule cannot start the sync itself) on queue `acquire`, abandoned on close, and waits for it, so the
schedule's `SKIP` covers a sync that outlasts its interval. A sync someone started meanwhile holds the ID: the firing's
run ends `cancelled` with `sync_running`.

### 4. Freshness
A scheduled source's SLO is its interval times the panel's factor (two hours for an hourly source). It is `stale`
once its last sync that landed data (`source.last_sync_at`, set by a succeeded or partial sync) is older than that;
`fresh` until then; `unknown` before its first; `off` when paused or without a schedule. S-01 and S-08 read it from
the API, worked out when they ask, so it is never older than the page.

`SourceFreshnessWorkflow` runs every quarter of an hour (a Temporal Schedule the control worker creates once). Its
sweep tells the members whose role holds `sources:write` once per episode, in the app and by e-mail as their
preferences say (`source.stale`), marks the source (`source.stale_notified_at`, Control migration 0021) and clears the
mark when a sync lands again, so the next episode tells them again. The organisation's channel carries
`source.status` both times so open pages refresh. A source never synced or paused is not told about. Waiting for a
sign-in is a stale source like any other: the sign-in notice says why, the stale one that its data is old.

The DRP contract does not change: its `freshness_hours` follows the data, as plan D6 says.

### 5. S-01 and S-08
S-01's Freshness column shows an app's state as a badge (Fresh, Stale, with the SLO in its title) and a file
source's as words (when files arrive). S-08 gains a Schedule tab for API sources: what runs now, and a choice of the
default, an interval of its own from those the floor allows, or only by hand; its overview shows the freshness, since
when a source is stale, and how often it syncs.

## Consequences
- A source that is deleted keeps costing a `delete` call per tenant sync (it answers not found); tenant syncs are
  rare (changes and worker starts). A future sweep may stop reading sources deleted long ago.
- The floor is one value for everyone until P8 makes it per tier; the API and S-08 read it from the panel already.
- Control migration 0021 is this task's; P4-T2a's catalog migration, which the plan numbered 0020, comes after it.
