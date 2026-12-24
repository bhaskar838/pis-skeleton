# ADR-0170: The Bridge fleet for staff
- Status: Accepted (P5-T8d). Builds on ADR-0158 (the Bridge in the control plane) and ADR-0169 (releases and their
  rollout); keeps to ADR-0015 (staff see metadata, more only by break-glass)
- Date: 2026-12-25
- Spec references: §9.3 (M-06), §8.8 (revocation from S-07 and M-06), §11.1

## Context
M-06 is where DCS staff watch the Bridge: which organisations have paired computers, whether they are heard, which
version they run, how a release goes, and how to end a pairing when a computer is lost or its certificate may be in
other hands. ADR-0169 made the releases' routes; the computers had only their owners' page (S-07).

A paired computer carries its owner's own words: its network name is often a person's ("PRIYA-LAPTOP"), and the folders
and companies on it are called what the owner called them.

## Decision

### 1. What staff see of a computer
Its ID, its organisation, its system, its agent's version, its state, how many things of each kind DCS may read there
(`tally: 1, files: 2`), what it is doing, and how it stood with the last release it was offered. Never its name nor any
label: `GET /v1/admin/bridge/agents` has no field for them. Someone on the phone with an owner finds the computer by the
organisation and by when it was heard; for more there is break-glass.

A computer has one state, by the panel's figures: `online`, `paused` (its owner paused it), `offline` (not heard for
`wheels.bridge_offline_minutes`) or `overdue` (not for `wheels.bridge_offline_notify_hours`: longer than an office's
night). Postgres works it out, so that the page's filters and its totals agree. The totals are the whole fleet's,
whatever the filters: a filter must not make a bad day look like a good one.

### 2. Staff end a pairing
`POST /v1/admin/bridge/agents/{agent_id}/revoke`, for `platform:bridge:write`, takes one of four reasons (`requested`,
`lost`, `unsafe`, `faulty`) and no free text, which would be one more place for an owner's data. What follows is what
follows the owner's own revoking (ADR-0158 §5): the relay hears of it at once, closes the connection and takes the
certificate no more. Also:
- it is audited in the organisation's own chain, with the staff member as its actor and the reason;
- the people who manage its sources are told, with the computer's name, which is theirs, and the reason in words;
- `revoked_by` stays empty: it names a person of the organisation, and staff are none.

Staff cannot pair a computer, nor undo a revocation: that takes a new code, made by the organisation.

### 3. The page
One page, `/bridge` under Wheels: the fleet by state, the releases with their rollout, then the computers. What a
release did to computers (`Went back: 1`) links to those computers. A rollout only moves by a person's hand; stopping
one by itself when computers go back is P9's, with the alerts it needs. Withdrawing needs a tick, revoking a reason:
neither can be undone.

## Alternatives considered
- **Show the computer's name to staff.** Convenient in support, but it is often a person's name, and nothing on this
  page needs it.
- **Free text as a reason.** Staff would write names and phone numbers into it, and the organisation would read it.
- **A page per computer.** There is nothing more to show than its row holds.
- **Leave revoking to owners alone.** A stolen laptop's owner may be the one who cannot sign in.

## Tests
`test_bridge_fleet.py` (integration): both staff roles read, no name of an owner's in the answer, each state and the
totals, every filter, pages without a gap or a repeat, the revoke's reasons, audit, notification and event, and that
support staff cannot revoke. The isolation suite refuses a customer's token on both routes. The page: `bridge.test.ts`,
`bridge.test.tsx`.

## Consequences
- The two permissions of ADR-0169 now cover the computers too; no role changes.
- A notification type more, `bridge.revoked`, which G-06 lets people turn off like the others.
