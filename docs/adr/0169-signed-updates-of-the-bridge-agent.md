# ADR-0169: Signed updates of the Bridge Agent
- Status: Accepted (P5-T4c). Carries out the plan's D7. Changes ADR-0157 §6 and ADR-0161 §1: one file of the agent may
  start a program (the founder's decision, 2026-12-24). Builds on ADR-0157 (the protocol), ADR-0158 (the Control DB's
  side) and ADR-0159 (the relay)
- Date: 2026-12-24
- Spec references: §5.9 (auto-update), §8.8 and the threat model's row on the agent's supply chain, §9.3 (M-06)

## Context
The agent runs on machines DCS cannot reach, in offices without an IT department. A fault in it, or a new kind of
software to read, must not mean a visit. But whoever can replace the agent's program runs code beside the owner's books:
the update path is the most dangerous thing the Bridge has. And an update that breaks the agent takes away the only way
to repair it.

So three questions decide the design: who may say what runs, what happens when a new release does not work, and how few
machines see a bad one.

## Decision

### 1. What a release is
A manifest (`ReleaseManifest`: its version, the oldest version it may replace, and each machine's file by SHA-256 and
size) and a signature over its exact bytes: ECDSA P-256, by a key that stays in KMS in production.
`scripts/bridge_release.py` makes both from the built programs, and puts each program under its SHA-256, the only name
an agent asks the downloads for. The programs are Authenticode-signed beside this (P5-T6a); neither signature stands in
for the other.

The agent carries two public keys, set by its build: the one in use and the next. A key is replaced by signing releases
with the next one once every agent carries it. The manifest has no address: the downloads' address is the agent's own.

### 2. Who decides what runs: the keeper
The program the installer put on the machine belongs to its administrator, and the agent's own account cannot write
there. It never changes by itself. It is the **keeper**: it starts the agent, which is itself again (`dcs-bridge work`)
or a release in the agent's folder, and it alone chooses. Before **every** start it checks the release's signature with
the keys built into *it*, and the program's hash. So whoever can write into the agent's folder cannot make it run
anything DCS did not sign, and a damaged file is noticed.

Between the two there are only words, one a line, that will never change, since a keeper may be years older than the
agent it starts: the agent says `connected` and `update <version> <seconds>`; the keeper closes the agent's input to
stop it.

An installer that brings a version as new as the release that runs takes over again.

### 3. One file may start a program
"No module may start a program" (ADR-0157) stays the rule for everything DCS or the network can touch. A keeper cannot
exist without the exception, so it is as small as one can be: `bridge_agent/internal/update/start.go` calls
`os.StartProcess`, for the installed program or a release that was just checked, with arguments of its own.
golangci-lint refuses `os/exec` and `plugin` everywhere as before, and now also `os.StartProcess`, `syscall`'s and
Windows' own ways, in every file but that one. Nothing DCS sends becomes a program's name or an argument.

The other way, a program that replaces its own file and exits, needs no exception. It was refused: the service's account
would have to own the program it runs, nothing would check it before a start, and a release that ends at once would end
the way back with it.

### 4. How a release arrives
1. The relay offers the newest release that is for this machine, may replace its version, and whose rollout has reached
   it. It takes the offer back (`WithdrawUpdate`) when the rollout stops.
2. The agent checks the signature, that the release is newer (**never older**: a stolen old release is no way in) and
   that it was not tried here before. Then it downloads the file, at most the size the manifest says, and keeps it only
   when its hash is right.
3. It waits for a good moment: no job runs, and the clock of the organisation is in the panel's update hours (05:00 to
   08:00, after the night's reads). A machine that is always off then changes over after three days, whenever no job
   runs.
4. The agent ends, and the keeper starts the release. It has 15 minutes (panel) to stay connected for half a minute, and
   three starts.
5. If it does not, the keeper goes back to what ran before. A release that **ended by itself** is at fault and is not
   tried again on this machine. One that only **did not connect** may be the victim of the office's internet: it is
   refused for good when the one before it connects where it could not, and forgiven when nothing could connect.

The agent tells DCS how it stands with a release: waiting, installed, rolled back, refused (signature, hash, not for
this machine), download failed. The owner reads the same on the local page.

### 5. How far a release goes: M-06
`bridge_release` (migration 0030) holds what staff handed in, and `/v1/admin/bridge/releases` is its API
(`platform:bridge:read` for all staff, `platform:bridge:write` for operations and admins).
- **Taken** only when a key of this deployment signed it (`DCS_BRIDGE_UPDATE_KEYS`; with none set, nothing is) and the
  contract allows its manifest. The same version with other bytes is refused: a version never changes. This check guards
  against mistakes; the agent's own is the one that counts.
- **Rolled out** to a percentage of machines, 0 at first. A machine's place is a hash of the version and its ID, so
  raising the figure only adds machines, and another release begins with others. The relay knows the version alone; a
  machine's owner is not asked.
- **Paused** (stands still) or **withdrawn** (for good). Machines that were offered it and have not changed over forget
  it within a minute.

Every step is audited in the platform's chain, and each organisation's own log says when its machine changed version
(`bridge.agent_updated`) or went back (`bridge.update_rolled_back`). Staff see counts per release, no organisation.

The relay's login can read releases and note how a machine stands. It can neither add one nor move a rollout.

### 6. Going back
There is no downgrade over the network, for us either: a release that turns out bad is withdrawn, and the older code
goes out again under a higher version. What the keeper does by itself (§4) covers the releases that do not start or
connect.

### 7. Settings
`wheels.bridge_update_start_hour` and `_end_hour` (the same hour twice: any time, for an urgent release),
`wheels.bridge_update_trial_minutes`, `wheels.bridge_update_patience_days`. A rollout is staff data, not a setting.

## Consequences
- The protocol gained `WithdrawUpdate`, two fields of `Policy` and more of `UpdateStatus`'s phases. v1 is still in the
  making (no agent is installed anywhere), so there is no new minor version.
- The version order, whom a release suits and the rollout's places are written twice, in Go and in Python, against the
  same examples (`contracts/examples/bridge/releases.json`).
- The keeper itself is replaced only by an installer. It is small, and its words with the agent are fixed; a fault in it
  is the one that still needs a person at the machine.
- `tests/bridge/test_update.py` runs it all with real programs: a machine changes over, takes a release that ends at
  once back by itself, and DCS and the owner see both.
- Staff watch the counts and stop a bad rollout themselves. A rollout that stops by itself above so many rolled-back
  machines is deferred (PROGRESS), until there are enough machines for a share to mean something.

## Alternatives considered
- **The system's own updater** (an MSI over the internet, apt and yum repositories): needs an administrator's rights at
  the moment of the update, and cannot go back by itself.
- **TUF or Sigstore**: made for many publishers and mirrors. One publisher, two keys and no downgrade need neither the
  metadata nor its expiry, which would leave a machine that was off for a month unable to update.
- **Trusting the relay's TLS alone**: then whoever takes over the relay runs code in every office.
