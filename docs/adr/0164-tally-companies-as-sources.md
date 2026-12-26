# ADR-0164: Tally companies as sources, and S-07
- Status: Accepted (P5-T8b). Builds on ADR-0118 (sources), ADR-0125 (schedules), ADR-0154 (a look that outlasts its
  request), ADR-0158 (the Bridge in the control plane), ADR-0160 (jobs), ADR-0162 and ADR-0163 (Tally). Changes
  ADR-0160 §7: DCS waits 22 hours for a machine, not 12
- Date: 2026-12-24
- Spec references: §5.9 (Bridge), §9 (S-01, S-07, S-08, S-09); Phase 5 plan D6 and P5-T8b

## Context
A computer can be paired, and a source of channel `bridge` can be synced. Nothing yet makes such a source, and its owner
has no page. The owner knows their companies by name, not by Tally's identifiers; Tally names only the companies open at that
moment; and the computer is someone's, who works on it during the day and turns it off in the evening.

## Decision

### 1. The companies are asked for when somebody asks
`POST /v1/bridge/agents/{id}/companies` asks the machine now and answers within 45 seconds, else `looking` (as a look into a
database does, ADR-0154): asking again joins the question under way. A machine that is offline or paused is not asked: the
answer says so at once.

The names stay in the job's row (`bridge_job.result`), which the relay wrote and control-api reads. They are not in the
workflow's history, a log or the audit entry, which has their number. A business's list of companies can be its list of
clients.

### 2. One company is one source
`POST /v1/sources` takes channel `bridge`, a machine, one of its Tallys, a company and the first day to read. Tally's GUID
says which company it is, so a renamed company stays the same source.

- An organisation reads a company once: a second source for it is refused (`company-already-read`, with the first one's
  ID). The company's vouchers would be in core twice otherwise, under two sources. Two people who ask at the same moment
  wait for each other.
- The month its financial year begins in is taken from the business profile (April when it says none).
- It needs the organisation's consent, as every source does. It holds no address and no password: there is nothing to seal.

### 3. What may change
The name, the schedule, whether it is paused, **which machine reads it, and the first day**. A business replaces its
computer and its sources go on: core IDs are made from the source and Tally's keys (ADR-0163), not from the machine. The
company cannot change, because another company is other data. Nothing moves while a sync runs.

A machine that was revoked, or a Tally its owner no longer allows, leaves the source as it is. S-08 says which of the two it
is, and a sync asked for is refused (409 `agent-revoked`, `resource-not-offered`).

### 4. Read at night, and gently when it was not
Tally answers one question at a time, and holds up the people working in it meanwhile.

- An interval of whole days fires **at night**, from `wheels.bridge_night_start_hour` (1) to `wheels.bridge_night_end_hour`
  (5) in the organisation's time zone, each source at its own time. Every day is the default (`wheels.computer_sync_minutes`).
- A computer that is off then, or has the company closed, is read when it comes back. DCS waits
  `wheels.bridge_job_wait_hours`, now 22: a computer turned on in the morning, or in the afternoon, is still read, and the
  way is free again for the next night.
- In that case the read happens while people work. The job says how long that is to be avoided (`hold_until`: the firing
  and `wheels.bridge_hold_hours`, 4). Before it, the agent keeps out of the office's hours; after it, it reads during them
  too, slowly (ADR-0161's throttle), rather than not at all.
- A scheduled job waits for a company that is not open. One that a person asked for says so at once: they are there to
  open it.
- A source its owner has synced more often than daily is read when it is due, at any hour: that is what they chose.

The cap on syncs at the same time (`wheels.max_concurrent_syncs`) counts only what DCS reads itself. A source that waits a day
for a computer takes nobody's place.

### 5. S-07, `/sources/bridge`
In the menu it is **Bridge**, the word the page on the computer uses. Its first sentence says who needs it: only a business
some of whose data lives on its own computer. Apps in a browser connect without it.

- **Paired computers:** name, online or paused, system, version, when last heard, and what each lets DCS read, by the
  name its owner gave it. *Show companies* asks; a company DCS reads already links to its source; *Read this company* takes a
  name and a first day, makes the source and starts its first sync.
- **Pair a computer:** the steps, and a code shown once and kept in the page's memory only.
- **Remove a computer** says what stops, asks once more, and disconnects it at once.
- The page looks again every five seconds while somebody looks at it. What an owner allows, pauses or switches off on a
  computer comes with no event, and the relay's own events are passed on once a minute: Phase 5's journey (P5-T13) once
  waited for ever on a computer that had been ready all along.
- The installers are not there yet, and the page says so (P5-T4c, P5-T6 bring them, with their SHA-256).
- Kinds of software an agent can offer and DCS cannot read yet are listed as such.

### 6. S-01, S-08 and S-09
A company's source is a synced source: a schedule, freshness, history, *Sync now*. What differs:

- S-08 shows the company, the first day, the computer and how it stands now, with what to do when it cannot be read. It has
  no Streams tab, no sign-in to test and no credential. Settings say where it is read and from which day.
- **A sync hands files over, and each file is read in a run of its own** (ADR-0147, ADR-0160 §7). S-09 shows a sync's steps
  for the one (asked, received, handed over) and a file's for the other. `RunDetailOut.files` says how many were handed
  over. Those are no longer counted as rows, which had added a drive's files to its source's rows as well.
- Every reason a machine, the relay or the worker can give has words that say what to do, and a test that none is missing.

## Alternatives considered
- **Asking for the companies in the background and keeping the list:** it would be out of date whenever a company is opened
  or closed, and DCS would hold the names of companies nobody chose.
- **A source per machine, with companies as its streams:** two companies differ in currency, financial year and permission,
  and a machine that is replaced would take the sources' history with it.
- **Reading every open company:** an accountant's computer has the books of other businesses open.
- **A nightly job that gives up in the morning:** an office that turns its computers off at night would never be read.

## Consequences
- The first read of a large company takes hours of a slow computer's time. The page says it is the longest, and that the
  company has to stay open.
- When clocks change for summer time, a source keeps its old hour until schedules are next put in step (at the latest when the
  control worker starts).
- O-03, S-02 and H-01 do not offer the Bridge yet: routing is P5-T9.

## Tests
- `services/control_api`: companies asked, joined, offline, paused and revoked; the same company twice, at the same moment
  too; each change and refusal; the night in every kind of time zone, over several days and across midnight.
- `services/acquire_worker`: 22 hours of waiting, `hold_until` for a scheduled sync and none for a person's, the list of
  companies with its job left in place for control-api.
- `bridge_agent`: `policy` and `work`: a job that waits for the office's hours to be over, and one whose hold has ended.
- `tests/isolation`: another organisation's machine and its companies are not found.
- `apps/web`: `lib/bridge`, `lib/sources` and the page's parts, with every reason's words.
