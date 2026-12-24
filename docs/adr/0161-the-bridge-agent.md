# ADR-0161: The Bridge Agent
- Status: Accepted (P5-T4a: the core; P5-T4b: the spool on disk, §6 and §7).
  Builds on ADR-0010 (Go, outbound-only mTLS), ADR-0157 (Bridge Protocol v1), ADR-0159 (the relay) and ADR-0160 (jobs).
  What it reads: Tally (ADR-0162), a folder (ADR-0168)
- Date: 2026-12-24
- Spec references: §5.9 (the Bridge Agent), §8.8 (Bridge Agent compromise), §16 R5; Phase 5 plan D6

## Context
A few businesses keep their books in software on a computer in the office. For those, and only for those, a small program
on that computer lets DCS read what the owner allows. It is the one part of DCS that runs on a machine DCS does not
control: an old Windows PC, switched off at six, behind a proxy nobody remembers, with a clock that may be wrong, used by
people who have other work to do. Whoever breaks into DCS must not get into that office through it.

## Decision

### 1. One program, `dcs-bridge` (`bridge_agent`)
A Go module of its own, without cgo and without starting another program (`os/exec` is denied by the linter; since
ADR-0169 its keeper starts the agent, and only what DCS signed). `agent.json`, which the installer writes, says which
relay to call and where to keep files. Everything else is either DCS's to say (the relay's `Policy`) or the owner's
(`settings`), and the owner's part is never sent to DCS: an inventory names a resource by an ID and the label the owner
gave it. Where something is, its password and the proxy stay on the machine (P5-Q7).

### 2. The vault
The private key is made on the machine and never leaves it. It, the owner's settings (with their passwords) and the
spool are sealed with AES-256-GCM under keys derived from one vault key, and the operating system keeps that
one: Windows by DPAPI for the service's account, Linux as a file only the service's user can read (0600, or the agent does
not start). A file cannot be renamed into another's place, and is replaced whole or not at all.

A vault made on another machine or for another account cannot be opened. It is set aside, not deleted, and the machine has
to be paired again: a copied disk is not a copied identity.

Both folders, data and logs, are the service's own and the administrators', whatever ProgramData gives to everyone: the
agent sets their access list each time it starts, and refuses a folder that belongs to another account.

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
- **The spool** keeps jobs and pieces until DCS has acknowledged them, in an SQLite file (`modernc.org/sqlite`, no cgo)
  where each job, end and piece is sealed on its own, bound to its place. One process has it open: a second agent on the
  machine does not start. It holds at most what the policy says (2 GiB) and never takes the disk's last GiB. When there is
  no room a job waits, ten minutes at most while nothing leaves, then fails (`SPOOL_FULL`): the disk is the client's.
  A power cut may lose the last changes, never their order, and DCS then asks again. A file that cannot be read, or a
  piece that was changed, is thrown away, and DCS asks again: nothing in it is the only copy of anything.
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

### 6. The owner's page
The agent answers at `127.0.0.1:18473`, and an address that is not this machine's alone is refused as a setting. There the
owner pairs the machine, says what DCS may read, pauses it, sets a proxy and reads the log.
- **It opens with its key only,** made at the first start and kept in the data folder, which administrators can read:
  every account of a shared computer reaches the address, and so does any web page open in its browser. The link carries
  the key after a `#`, which a browser does not send, and the page then sends it as a header. There is no cookie: a cookie
  would go to every other port of the machine too. A request must name the page by its own address and come from it, so a
  name that someone points at 127.0.0.1 opens nothing.
- **What was typed as a secret is never shown again,** nor sent to the page. An adapter gives the page its form and its
  words (`Form`, `Offer`, `Place`), and what the owner typed becomes a resource only when the adapter finds it whole.
- The page is plain HTML and JavaScript from the program itself, under a policy that allows no other source and no inline
  script. It writes text, never HTML. Every state, problem and refusal has words there, and a test reads them.
- **The command line does the same** through the page: `dcs-bridge status`, `pair <code>`, and `page`, which prints the
  link. The installers make a shortcut of that link (P5-T6): the program itself never opens a browser.
- **A silent install** leaves its code in `pairing-code` in the data folder. The agent reads it once at its start and
  deletes it before trying it; on a machine that is paired already it is ignored.

### 7. Out of the way
- **Working hours.** A job that exports waits until the office is closed, by DCS's clock and the organisation's time zone
  (the policy's `business_hours`), and rests between two questions when the office opens (`Output.Rest`). Someone who
  pressed *Sync now* does not wait; nor do the jobs that only list companies or tables. The last policy is kept, so a
  machine that starts without a network still knows its hours.
- **The processor.** On Windows a job object caps the agent at the policy's share of the machine (20%), below the usual
  priority for the processor and the disk. On Linux systemd does (`CPUQuota=20%`, `Nice`, `IOSchedulingClass=idle`): a
  service cannot loosen its own unit, so the panel's value reaches Windows machines, and an administrator's
  `systemctl edit` the others.
- **The services.** `dcs-bridge run` answers Windows' service manager as `DCSBridge`, or runs under systemd as a user of its
  own (`packaging/systemd/dcs-bridge.service`): no capabilities, a read-only system, its own two folders. One that cannot
  run ends with an error, and is started again. The installers register them (P5-T6).

## Alternatives considered
- **Identity in the Windows certificate store or a TPM:** machines this old often have no TPM that works; the store adds
  no protection DPAPI does not give, and a second way on Linux.
- **A setting for gRPC or WebSocket:** nobody in the office could answer it.
- **Proxies with NTLM or Kerberos sign-in:** they need the domain's password or the machine's account. IT can let the
  relay's one name through without a sign-in (P5-Q11).
- **Going on with a job that ran when the machine stopped:** Tally has no cursor to go on from, and the parts would not be
  of one moment.
- **A page without a key, on a random port:** any account of the machine finds the port.
- **Opening the page through DCS's website:** then DCS could change what the owner allows, which is the one thing it must
  not be able to do.
- **Files instead of SQLite for the spool:** the order of changes after a power cut would be ours to get right.
- **Letting the relay say what a resource is:** then whoever holds the relay could point the agent at another machine in
  the office.

## Tests
- `bridge_agent`: each package with the race detector; the loop and the session on a fake clock against a scripted relay
  (backoff, every reason to disconnect, renewal, revocation, resuming, a slow line, a wrong clock, a paused owner), and
  over real TLS both ways in, through proxies that sign in, refuse and open TLS.
- `tests/bridge/test_agent.py` (integration): both programs as they are shipped, on a real Control DB: a code left by an
  installer, a job the owner never allowed, a restart, a revocation.
- What only Windows has (DPAPI, the folders' access lists, WinHTTP's proxy, the job object, the service) is tested on CI's
  Windows runner.

## Consequences
- An agent only ever sees the resources its owner allowed, so S-07 can offer nothing the local page has not.
- Changing the service's account means pairing again.
