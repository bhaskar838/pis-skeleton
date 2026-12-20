# ADR-0123: The token lifecycle
- Status: Accepted (P4-T5c). Builds on ADR-0122 (the OAuth broker: the tokens as the source's `oauth_token`
  credential, opened only by the acquire worker), ADR-0117 (the acquire worker, `SyncSourceWorkflow`, the egress
  guard), ADR-0108 (H-01) and ADR-0121 (S-01, S-08)
- Date: 2026-12-20
- Spec references: §5.5 ("token refresh runs as a scheduled workflow 10 minutes before expiry. Refresh failure →
  source status `NEEDS_REAUTH` → notification"), §9.2 H-01 ("Needs your attention" tasks: reviews, re-auth) and S-08
  (re-auth), §14 Phase 4 acceptance ("a token expiry → auto-refresh; a revoked token → NEEDS_REAUTH + notification
  within 5 min"); Phase 4 plan D5

## Context
An OAuth access token lasts minutes or hours; the refresh token that renews it may be static or rotating. A rotating
refresh token works once: two refreshes that race spend it twice, and the vendor then refuses both and the sign-in
is lost. A sync finds a dead token only when it runs, which for a daily schedule is a day late, while the acceptance
asks for `needs_reauth` and a notification within five minutes of a revocation. And whatever keeps the tokens must
open them, which only the acquire worker may (plan D4), while the source's status, the audit chain and the
notifications are the control plane's.

## Decision

### 1. One `TokenWorkflow` per OAuth source, its only refresher
`TokenWorkflow` (queue `acquire`, ID `wf:token:<tenant>:<source>`) keeps one source's tokens. Nothing else refreshes
them, so whoever needs a fresh token asks it, and the vendor sees one refresh however many ask. Its history holds IDs,
statuses, reason codes and expiry times, never a token: the tokens stay in the credential, opened inside activities.
After 200 loop turns (about a day of probes) it continues as new, carrying its generation (how many token sets it has
known) and whether it waits for a sign-in.

### 2. Refresh ahead: `acquire.refresh_token`
Ten minutes before the access token expires the workflow runs `acquire.refresh_token`. The activity opens the
credential and refreshes only when forced or due (a call that is neither answers `fresh` and asks nothing of the
vendor), with Authlib behind the egress guard (the token host only) and the deployment's app, as the code exchange
does (ADR-0122 §6). The answer becomes a `TokenSet` by the provider's semantics (a static refresh token kept, a
rotating one replaced) and is sealed in place of the old set. Its result is a status: `refreshed` (with the new
expiry), `fresh`, `refused` (the vendor's `invalid_grant`: only a new sign-in helps), `retry` (out of reach, an
error, no app configured: tried again five minutes later) or `gone`. A token without a refresh token is `fresh` with
`can_refresh` false: the probe alone watches it. The activity is tried at most twice in a row: a rotating refresh
token is spent once the vendor answers, so a third attempt can only be refused.

### 3. The probe: `acquire.probe_token`, every five minutes
Every five minutes the workflow runs the connector's own check (`CHECK`, the cheap call a sync makes first) with the
stored access token, through the same session, guard and base address as a sync (`vendor_base_url`, so the
simulator stands in when the deployment names it). `ok`; `refused` for a 401; `retry` for anything else; `paused`
for a paused source, which is not probed; `gone`. A refused probe forces one refresh and probes again. This is the
five minutes of the acceptance: a revocation is seen at the next probe.

This replaces ADR-0122 §1's "probe address in the provider files" (plan D5): the connector's check needs no new
field, tests the scopes the connector reads with rather than the sign-in alone, and is already replayed by every
connector's cassettes.

### 4. A sync's 401 asks the workflow, by signals
`SyncSourceWorkflow`'s `begin` says whether the source is an OAuth source. When its extract's check is refused
(`unauthorized`), the sync signals `refresh` to the source's `TokenWorkflow` with its own workflow ID and waits up to
two minutes for the `token_answer` signal; given a usable token it extracts once more, else it fails as refused.
Signals, not Temporal updates: the time-skipping test server runs them, and a sync that has given up simply ignores a
late answer. When no `TokenWorkflow` runs, nobody may refresh and the sync does not try.

Single flight by generation: each request records the generation it saw. A forced refresh serves every request that
arrived before it began; a request that arrives while it runs is served by its result, since it saw an older
generation by the time it is read. So three syncs refused at once cause one refresh.

### 5. Refused for good: `sources.needs_reauth`, on the control worker
When the vendor refuses the refresh token, or still refuses a freshly refreshed access token, the workflow asks the
control worker (queue `control`) for `sources.needs_reauth` and then waits. In one transaction the activity turns an
`active` (or `error`) API source to `needs_reauth`, audits `source.needs_reauth` with the reason code
(`refresh_refused`, `token_refused`; actor `system:token`), and notifies the organisation's members whose role holds
`sources:write` (owner, admin, data manager) with the new type `source.needs_reauth`, in the app and by e-mail as
each one's preferences say. A source already waiting, paused or deleted is left as it is, so nobody is told twice.
The organisation's channel then carries `source.status` (IDs and the status only) so S-01 and S-08 refresh. An
organisation and tenant that do not match are refused and not retried.

Waiting, the workflow neither refreshes nor probes, and answers every sync's request `needs_reauth` at once (a
`needs_reauth` source is refused by the sync route and by `begin` anyway). It still wakes once a day, asking nobody,
so its turns go on counting toward continue-as-new; a workflow with no timer at all is also one Temporal's
time-skipping test server ends at its run timeout.

### 6. A sign-in starts or wakes it
A callback that stored tokens signal-with-starts the source's workflow with `stored("signed_in")` after its
transaction commits (`reauth.keep`); the workflow counts a new generation, learns the new expiry and probes from
then on. A Temporal out of reach is logged, never fails the callback. At its start the control worker runs
`reauth.ensure`: `stored("ensure")` for every API source holding OAuth tokens that is not deleted, which starts the
workflows that ended or were never started and changes nothing in those running. A workflow whose source has
nothing left to keep (deleted, another auth, no tokens) ends.

### 7. The web app
H-01: the Sources tile says how many sources need a new sign-in before anything else, and each such source is a
"Needs your attention" task ("sign in to its app again to keep it syncing") ahead of failing ones, never listed
twice. S-01 and S-08 refresh on `source.status`; S-08's sign-in (ADR-0122 §9) is the re-authorisation. G-06 lists the
new notification type from the API.

## Consequences
- The vendor sees one refresh per source at a time; a rotating refresh token is never spent twice by DCS.
- A revoked sign-in becomes `needs_reauth`, audited and notified, within about five minutes, whether or not a sync
  runs; an expiring token is renewed ten minutes ahead.
- Each OAuth source costs a probe every five minutes against the vendor's rate limit; D8's buckets (P4-T6b) are to
  count it with the syncs.
- A rotating refresh token answered by the vendor but not stored (the database failing in between) is lost: the next
  refresh is refused and the owner signs in again. Retrying the vendor cannot recover it.
- The workflow and the sync share only IDs and statuses; the tokens never enter Temporal.
