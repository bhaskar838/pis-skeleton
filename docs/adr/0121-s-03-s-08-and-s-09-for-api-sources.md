# ADR-0121: S-03, S-08 and S-09 for API sources
- Status: Accepted (P4-T9a)
- Date: 2026-12-19
- Spec references: §9 S-01, S-03, S-08, S-09; §5.4; Phase 4 plan P4-T9a, D1; ADR-0039, ADR-0099, ADR-0117, ADR-0118

## Context
An organisation can now connect a key-auth source through the API (ADR-0118), and a sync reads it (ADR-0117).
The web app had no page for any of this. Its source pages (ADR-0039) knew only files: a run was a file, its rows the
parser's, and its reasons the parser's codes. Milestone A needs a person to connect Razorpay, test it, choose what to
read, sync it, and see what each stream gave. OAuth (P4-T5b), schedules (P4-T6a), re-authorising (P4-T5c) and the
catalog search (P4-T9b) come later in the phase.

## Decision

### 1. A sync's counts reach the API
- `RunDetailOut.streams` lists each stream of an API sync, sorted by name. Each entry gives:
  - its status (`read`, `empty`, `failed`);
  - its pages, records and tables;
  - its reason code, if it failed;
  - its log lines by level, as counts.
- These come from the run's stats, which the acquire worker writes (ADR-0117). They are counts and codes, never a value.
- An API run's `rows` are its records (the acquire worker's `outcome_stats` now adds them up), and its `datasets` its
  tables. A file run's are still the parser's.
- `batch_id` falls back to the stats' batch, since an API run has no registration row.
- S-01's numbers count the same way: a source's rows add up both kinds of run, including partial ones. A partial run
  counts as a problem.

### 2. S-03: `/sources/new/api` and `/sources/new/api/[connector]`
- Both pages need `sources:write`.
- `/sources/new/api` lists the connectors this release ships (`GET /v1/connectors`). S-01 links to it with
  "Connect an app".
- `/sources/new/api/[connector]` draws its form from the connector's spec (`GET /v1/connectors/{id}`, plan D1):
  - a name (the connector's, to start with);
  - the key auth's fields, with a choice of auth when the spec has more than one;
  - the settings;
  - the streams, with the spec's `default` streams chosen.
- A secret field is a password input that the browser neither fills in nor remembers. The auth's `help` is shown
  as text.
- The settings form reuses T-04's JSON Schema form (`paramFields`, `readParams`; ADR-0099): one field per plain
  property. A schema the form cannot draw is edited as JSON.
- `lib/connectors.ts` checks each credential field the way `credential_errors` does: required, within its length,
  matching its pattern. A pattern the browser cannot compile is left to the API, which checks everything again.
  Messages name the rule, never the value.
- **Connect, then test.** `POST .../check` needs a stored credential, so there is no test before the source exists.
  "Connect and test" does three things in order:
  1. creates the source;
  2. clears the credential from the form's state;
  3. tries the sign-in.
- If the app refuses the sign-in, the source stays. The page words the reason and asks for the credential again
  (`PATCH` with `credentials`, then a new check).
- "Sync now" is offered only after a sign-in passes, and opens the new run's S-09. If a sync is already under way
  (409 `sync-running`), it opens that run instead.
- A connector that signs in only through OAuth says so: OAuth is P4-T5b.

### 3. S-08 for an API source
- **Overview** adds:
  - the app and how it signs in;
  - whether DCS holds a credential, and since when;
  - how many streams it reads;
  - for `sources:write`, "Sync now" (only while the source is active and holds a credential) and "Test sign-in".
- A `needs_reauth` source says to save a new credential.
- Its counts are named "Records read", "Syncs" and "Last successful sync".
- **Streams** is a new tab, for API sources only. It reads `POST .../discover`, which comes from the spec and never
  calls the app. The tab shows each stream and how it is read: from where the last sync stopped when it has a cursor,
  in full otherwise. People with `sources:write` save the choice with `PATCH` `streams`.
- **Sync history** drops the File column and names its rows "Records". "Synced now" names a manual sync.
- **Settings** adds:
  - the connector's settings, drawn as in S-03 from the source's current values;
  - "Replace the credential", using the auth the source connected with (another auth is a new source, ADR-0118).
- The name and pause controls are unchanged. For an API source, pausing says that DCS stops syncing it and that a
  sync already under way finishes.
- S-01's list gains the "App connection" filter. An API source's line names its connector, and its freshness is
  "When synced" until schedules arrive (P4-T6a).

### 4. S-09 for an API sync
- An API sync is titled "Sync". Its timeline has four steps: asked for, signed in, data read and stored, datasets
  recorded.
- The timeline steps:
  - A sync that read no stream stopped at signing in. That step's note is the reason.
  - A sync that finished without new records skips the last step ("Nothing new to record").
  - A cancelled sync skips the steps it never reached.
- A partial sync says how many streams failed and that the next sync tries them again from where they stopped.
- "The sync" card gives the streams read out of those chosen, the records and the tables.
- A table lists each stream: its status, pages, records, tables, and notes (the reason in words, and how many errors
  and warnings it logged).
- The run's datasets are listed as for a file.
- **Reasons** for an API source are the connector's codes (`CheckReason`, plus the acquire worker's
  `connector_unknown`, `source_paused`, `source_deleted` and `source_needs_reauth`). `lib/connectors.ts` words them.
  `runReason` picks these words or the parser's by the source's channel.
- Pages that follow a run also refresh on the acquire worker's `sync.status` events.

### 5. Secrets on the page
- A credential exists only in the form's state until a server action sends it to control-api.
- After a successful save, the form state is cleared. No server action returns a credential, logs one or puts one in
  a revalidated page.
- `ApiSourceOut` says only whether DCS holds a credential (ADR-0118). The page claims no more than that: it is
  "stored encrypted with your organisation's key" and "no page shows it again".

## Consequences
- A person can connect Razorpay, test it, choose its streams, sync it and read each stream's counts without leaving
  the web app. This is milestone A's journey.
- S-09 shows a stream by its name, not its title: the run detail does not carry the connector's spec, and reading
  the spec for every run page would cost a call for a label.
- Deferred:
  - OAuth's button (P4-T5b);
  - the Schedule tab and freshness (P4-T6a);
  - H-01's re-authorise tile (P4-T5c);
  - Schema & drift (Phase 7).

## Tests
- `apps/web/lib/connectors.test.ts`: key auths, credential checks (no value echoed), default streams, the settings
  form and its JSON fallback, the create body, and the reasons' words.
- `apps/web/lib/sources.test.ts`: S-01's line and freshness, triggers, reasons by channel, stream labels, log counts,
  and the sync timeline (succeeded, nothing new, partial, refused, cancelled, queued).
- `apps/web/components/sources.test.tsx`:
  - S-03 draws its form from the spec and checks it before sending.
  - S-03 connects, tests, forgets the credential and syncs; it asks again after a refusal and shows the API's
    refusal.
  - The Overview's controls, including opening a sync already under way.
  - The Streams tab, including read-only access.
  - Settings and credential replacement.
- `services/control_api/tests/test_sources_unit.py`: an API run's counts and streams. `test_source_ops.py`
  (integration): a partial sync's run detail, the source's rows and its problems.
