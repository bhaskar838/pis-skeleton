# ADR-0161: The Bridge Agent
- Status: Accepted (P5-T4a: the core; P5-T4b adds the spool on disk, the local page, the services and working hours).
  Builds on ADR-0010 (Go, outbound-only mTLS), ADR-0157 (Bridge Protocol v1), ADR-0159 (the relay) and ADR-0160 (jobs)
- Date: 2026-12-24
- Spec references: §5.9 (the Bridge Agent), §8.8 (Bridge Agent compromise), §16 R5; Phase 5 plan D6

## Context
A few businesses keep their books in software on a computer in the office. For those, and only for those, a small program
on that computer lets DCS read what the owner allows. It is the one part of DCS that runs on a machine DCS does not
control: an old Windows PC, switched off at six, behind a proxy nobody remembers, with a clock that may be wrong, used by
people who have other work to do. Whoever breaks into DCS must not get into that office through it.

## Decision

### 1. One program, `dcs-bridge` (`bridge_agent`)
A Go module of its own, without cgo and without starting another program (`os/exec` is denied by the linter). `agent.json`,
which the installer writes, says which relay to call and where to keep files. Everything else is either DCS's to say (the
relay's `Policy`) or the owner's (`settings`), and the owner's part is never sent to DCS: an inventory names a resource by
an ID and the label the owner gave it. Where something is, its password and the proxy stay on the machine (P5-Q7).

### 2. The vault
The private key is made on the machine and never leaves it. It, the owner's settings (with their passwords) and, from
P5-T4b, the spool are sealed with AES-256-GCM under keys derived from one vault key, and the operating system keeps that
one: Windows by DPAPI for the service's account, Linux as a file only the service's user can read (0600, or the agent does
not start). A file cannot be renamed into another's place, and is replaced whole or not at all.

A vault made on another machine or for another account cannot be opened. It is set aside, not deleted, and the machine has
to be paired again: a copied disk is not a copied identity.

### 3. The one connection
Always outbound, TLS 1.3 to the relay itself.
- **Two ways in** (ADR-0160 §5): gRPC first. Whenever a connection does not get through at all, the next try takes the
  other one; an answer from the relay, even a refusal, is not a reason to change.
- **Proxies.** The owner's choice, else the environment's, else the system's own for services (WinHTTP on Windows). A
  tunnel (`CONNECT`), with Basic sign-in when the address carries a name and password. The proxy sees where the agent goes
  and nothing else. A proxy that opens TLS is told apart (`not_the_relay`) and never worked around: IT has to let the
  relay's name through.
- **Waiting.** From one second to five minutes, doubled each time, spread at random so that an office's machines do not
  come back together. What the relay asks for wins, up to a day. `REPLACED` waits ten minutes: two machines with one
  identity must not take the place from each other for ever. A suspended organisation, or an agent too old, is asked again
  after an hour. A change of the owner's (perhaps the proxy) ends any wait.
- **The certificate** is renewed in the last third of its life, by the relay's clock and not the machine's. The next one is
  in the vault before the agent uses it. A machine that was off until its certificate ended is paired again.
- **Revoked:** the identity, the jobs and what they read are deleted. The owner's settings stay, for the same organisation;
  another one starts with nothing allowed.
- **Why it is not connected** is one of a fixed list of problems, which the local page words. An error's own text goes to
  the log only.

A slow line is the normal case. One piece is at most 1 MiB before compression; heartbeats and inventories go before
pieces, and one that has not gone yet is replaced by the next rather than queued behind it.

### 4. Jobs
**What the machine will do is decided on the machine.** A job is refused, with a reason, when it has a field this version
does not know (it may be a limit), breaks the protocol, is about something the owner does not offer *now*, or is not one
its adapter takes. It is looked up again when its turn comes, which may be hours later. So a DCS that somebody else runs
can ask only for the typed reads of ADR-0157, of the things the owner listed. The resource's label and place come from the
settings, never from the job.

- One job at a time for each resource. A deadline is held to DCS's clock (`Welcome.relay_time`).
- **The spool** keeps jobs and pieces until DCS has acknowledged them. When it is full a job waits for room, ten minutes at
  most while nothing leaves, then fails (`SPOOL_FULL`): the disk is the client's.
- **After a restart** jobs that waited begin, and what finished ones read is still sent. One that ran is dropped, and DCS
  sends it again as its next attempt: half an export cannot be gone on with.
- **The owner's pause** ends what runs, and DCS is told so; what has been read is still sent, because the owner allowed it
  when it was read.
- An adapter gives documents through `Output`, which cuts, compresses and hashes them; it never touches the connection or
  the spool. One that panics fails its job, and nothing else.

### 5. Logs
On the machine only, as every DCS service writes them, through the same redaction (`contracts/examples/bridge/redaction.json`),
in four files of at most 10 MiB. A pairing code, a proxy's address with its password and a resource's label are not in
them. DCS learns outcomes and reasons as enums, and never an error's words.

### 6. Pairing without a page
A silent install leaves its code in `pairing-code` in the data folder. The agent reads it once at its start and deletes it
before trying it; on a machine that is paired already it is ignored.

## Alternatives considered
- **Identity in the Windows certificate store or a TPM:** machines this old often have no TPM that works; the store adds
  no protection DPAPI does not give, and a second way on Linux.
- **A setting for gRPC or WebSocket:** nobody in the office could answer it.
- **Proxies with NTLM or Kerberos sign-in:** they need the domain's password or the machine's account. IT can let the
  relay's one name through without a sign-in (P5-Q11).
- **Going on with a job that ran when the machine stopped:** Tally has no cursor to go on from, and the parts would not be
  of one moment.
- **Letting the relay say what a resource is:** then whoever holds the relay could point the agent at another machine in
  the office.

## Tests
- `bridge_agent`: each package with the race detector; the loop and the session on a fake clock against a scripted relay
  (backoff, every reason to disconnect, renewal, revocation, resuming, a slow line, a wrong clock, a paused owner), and
  over real TLS both ways in, through proxies that sign in, refuse and open TLS.
- `tests/bridge/test_agent.py` (integration): both programs as they are shipped, on a real Control DB: a code left by an
  installer, a job the owner never allowed, a restart, a revocation.
- What only Windows has (DPAPI, WinHTTP's proxy, the version) is tested on CI's Windows runner.

## Consequences
- An agent only ever sees the resources its owner allowed, so S-07 can offer nothing the local page has not.
- Changing the service's account means pairing again.
