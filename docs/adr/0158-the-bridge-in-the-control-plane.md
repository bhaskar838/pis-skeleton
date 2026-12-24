# ADR-0158: The Bridge in the control plane
- Status: Accepted (P5-T3b). Builds on ADR-0157 (Bridge Protocol v1), ADR-0117 (a login per worker) and ADR-0011
  (panel settings)
- Date: 2026-12-24
- Spec references: §5.9, §8.8 (Bridge Agent compromise), §10.1 (`/v1/bridge/...`), §11.1 (`bridge_agent`); Phase 5 plan
  D5, D6, D12

## Context
An organisation pairs machines, sees them and revokes them in the web app. The relay, a Go program that faces the
internet, needs to know which agents exist and to keep their state. It must not become a way to the rest of the
Control DB, and it cannot write the audit log: the hash chain is `control_api.audit`'s.

## Decision

### 1. Tables (Control migration 0028)
- `bridge_agent`: a paired machine, its certificate's SHA-256 (and the next one's, until the agent first uses it), when
  it was last heard, and `resources`: what its owner lets DCS read there. The SPEC calls that column `adapters`; an
  agent has several resources per adapter, so it lists those.
- `bridge_pairing`: a pairing code, used once.
- `bridge_pairing_try`: tries per address and hour, over every replica.
- `bridge_event`: what the relay did that the audit log must say (§4).

`bridge_job` and `bridge_chunk` come with the jobs (P5-T3d) and `bridge_release` with updates (P5-T4c), each beside the
code that uses it.

### 2. Pairing codes
Eight characters of 31 (no 0, 1, I, L or O), about 40 bits, for 15 minutes (panel). The answer that makes one is the
only place it appears. Postgres keeps HMAC-SHA256 of it under `DCS_BRIDGE_PAIRING_KEY`, which only control-api and the
relay hold: 40 bits hashed without a key could be tried out in minutes by whoever reads the table.
`contracts/examples/bridge/pairing.json` fixes the computation for both languages. An organisation may have 20 codes
waiting, so an IT department can install on several machines at once.

### 3. The relay's login, `dcs_control_bridge`
Forced row-level security, one organisation at a time; only looking up a code needs the platform's scope, since the
code says whose it is. The grants are per column:
- it **cannot revoke an agent or undo a revocation**, make a code or prolong one;
- of an organisation it reads four values through the view `bridge_org`: tenant, name, status and time zone;
- it reads the panel's values, and no other table.

### 4. The audit log, by an outbox
The relay inserts a `bridge_event` in the transaction that pairs an agent or renews a certificate.
`BridgeSweepWorkflow`, every minute, writes each into the organisation's chain (with the address the machine paired
from), deletes it in the same transaction and tells the organisation's channel. An event cannot be lost and cannot be
written twice.

### 5. Revoking
`DELETE /v1/bridge/agents/{id}` sets the status. A trigger tells every replica at once (`NOTIFY dcs_bridge`, the agent's
ID and nothing else), so the stream closes then and not at the next heartbeat. There is no way back: the machine is
paired again and is a new agent. No revocation list is needed, because only the relay reads these certificates and it
asks this table each time.

### 6. Online and offline
An agent is online while it was heard within `wheels.bridge_offline_minutes` (3). A closed stream alone does not make it
offline: agents reconnect in seconds. After `wheels.bridge_offline_notify_hours` (24) the people who manage sources are
told once per episode, as for stale sources (ADR-0125).

## Alternatives considered
- **The relay asks control-api over HTTP:** another internal API and key, and a relay that stops when control-api does.
- **The relay writes the hash chain:** the canonical form and its locking in a second language, on the one log that must
  never fork.
- **A plain SHA-256 of the code:** see §2.
- **Temporal in the relay:** a job would reach a replica that does not hold the agent's stream (plan D5).

## Tests
- `test_bridge_unit.py`: the alphabet is exactly the contract's; the HMAC is the example's.
- `test_bridge.py`: the routes, the limit under simultaneous requests, `NOTIFY` heard on the relay's login, the sweep.
- `tests/isolation`: the three routes with another organisation's agent; `test_bridge_role.py`, everything the relay's
  login may not do, in both scopes.

## Consequences
- Two new secrets per deployment: `DCS_CONTROL_BRIDGE_PASSWORD` and `DCS_BRIDGE_PAIRING_KEY` (`make env` adds them).
- Changing the pairing key ends the codes that are waiting, and nothing else.
