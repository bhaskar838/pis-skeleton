# ADR-0175: SSH tunnels to databases
- Status: Accepted (P5-T2b). Builds on ADR-0154 (database sources), ADR-0166 (what a server is trusted by, and a
  credential held to its hosts) and ADR-0174 (key pairs DCS makes). Changes the plan's D4 in two places (§1)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors), §5.10 (credentials), §8.8 (SSRF), §13 Phase 5; Phase 5 plan D4,
  P4-Q7, P5-Q8

## Context
Many owners' databases answer inside their own network only, and should. Opening one to the internet for DCS is the
worst way in. Where the owner has a server that takes SSH from outside (a bastion), DCS can sign in to that and be let
through to the database: nothing new is opened, and the owner can end it by deleting one line of a file.

## Decision

### 1. A tunnel lives as long as a connector's session
`acquire_worker/tunnel.py`. For each session of a database connector (a check, a look, a table being read) the worker
signs in to the SSH server and opens a port on its own loopback; the engine's driver connects to that, and each of its
connections becomes one the SSH server opens to the database. When the session ends, both are gone.

Two things differ from the plan:
- **asyncssh, not Paramiko.** asyncssh is in the product already (the SFTP drop, ADR-0037); a second SSH library would
  be a second one to follow for security fixes. It runs on an event loop in a thread of its own beside the driver.
- **In the acquire worker, not the Connector SDK.** Only the worker connects to anything; the SDK gets a way to reach a
  server (`Reach`) and does not know that this one is a tunnel.

What DCS offers the server is fixed in the code: public key sign-in with the one key; no password, no agent, no SSH
configuration or known hosts of the machine it runs on, no request for a shell, nothing the server would open towards
DCS. Host keys of the kinds Ed25519, ECDSA and RSA with SHA-2; not DSA, not RSA with SHA-1.

### 2. DCS's key, and the line for `authorized_keys`
The worker makes an Ed25519 pair for the source and seals its private half (ADR-0174), as a credential of its own kind,
`ssh_key`, beside the database's sign-in. `POST /v1/sources/{id}/key-pair` makes a new one. The source shows a line for
the owner to add on their server:

```
restrict,port-forwarding,permitopen="db.internal:5432",command="exit 1" ssh-ed25519 AAAA... dcs
```

Whoever holds DCS's key can open a way to that one database, which still asks for its own user and password.
- `restrict` alone forbids a terminal, an agent and X11, but still runs any command it is sent. `command="exit 1"` puts
  that in the place of every command, shell and SFTP session. The plan's line did not have it; the test on a real
  OpenSSH server is what showed the need.
- What the line does not forbid is a listening port on the server's own loopback (`ssh -R`). `permitlisten` would, but
  an OpenSSH before 7.8 ignores a whole line that has an option it does not know, and DCS would be refused without
  anyone seeing why. An owner who wants that closed too sets `AllowTcpForwarding local` for the user in `sshd_config`.
- The database's host goes into a quoted option, so behind an SSH server it must be a plain name or address.

### 3. The server is known by the host key its owner confirmed
- `POST /v1/sources/{id}/ssh-host-key` (`sources:write`, audited) shows the key the server presents now, with the
  fingerprint `ssh-keygen -l` prints on the server. DCS does not sign in to look, and nothing is trusted by looking.
- The owner confirms it with a patch (`ssh.host_key`). Until then every use ends with `ssh_host_key_unconfirmed`, before
  DCS says who it is.
- **Another key later** ends the sync with `ssh_host_key_changed`, again before DCS says who it is. The control worker
  marks the source `error`, so that no schedule tries again, and tells the people who manage sources, once
  (`source.host_key_changed`). The source runs again when the owner has confirmed the new key. No other change mends it
  but the database's credential typed again.
- A key belongs to a host and port: the source forgets it when either changes, not when the user does.

### 4. What the database's credential is for
A host's name behind an SSH server means the machine that server finds under it. So the SSH server is one of the hosts a
credential is sealed for (ADR-0166 §4). Whoever adds a tunnel, takes it away or names another server types the
database's password again; a data manager cannot send the stored one through a server of their own. DCS's own key is
held to no host: a signature tells the server that receives it nothing it can use elsewhere.

Another server, or another port of it, may also lead to another database: what DCS found is forgotten and every table is
read whole, as when the settings change (ADR-0154 §5), and it cannot be done under a sync.

### 5. The guard, and TLS inside
The SSH server goes through the egress guard as a database does: its name resolved once, a public address only, the
connection made to the address that was checked. The database behind it is resolved by the server, and may be private.
MongoDB's service record is not asked for: it would name hosts DCS cannot see.

Inside the tunnel the engine's driver takes TLS or does without, as the server offers (P5-Q8): the way there is already
encrypted, and the last part is the owner's network. An owner who gave a CA or a pinned certificate has it checked there
too. BigQuery and Snowflake have no tunnel: they are the vendor's address.

### 6. What it says when it fails
| Reason | It means |
|---|---|
| `ssh_unreachable` | no answer, not an SSH server, none of the algorithms DCS takes, or it went away |
| `ssh_host_key_unconfirmed`, `ssh_host_key_changed` | §3 |
| `ssh_refused` | it did not take DCS's key for this user |
| `ssh_forward_refused` | it let DCS in but not through: the line, or `AllowTcpForwarding` |
| `ssh_database_unreachable` | it found no database at that host and port, or was still trying when the driver gave up |

The driver sees only a connection that ends; the tunnel knows why, and its reason is the one given. Hosts and users are
in no log line and no audit entry; asyncssh's own log, which names them, is kept at warnings.

The panel's `wheels.ssh_connect_timeout_s` (20 seconds) is how long a sync waits for the SSH server; a check waits six,
so that the tunnel, the database and one statement fit in the 25 seconds a person waits.

## Consequences
- S-04's and S-08's form for the server, the line and the host key is P5-T8c's (ADR-0176); until then only the API makes a
  tunnel.
- A tunnel is opened per session, so a sync of forty tables signs in to the SSH server some forty times. Servers that
  ban an address for many sign-ins count failed ones, which these are not.
- The owner compares the fingerprint. One who confirms without looking is no worse off than with any SSH client's first
  question, and any later change is still caught.

## Alternatives considered
- **The owner uploads a private key**: it would be a key that opens their server to a person, copied into a browser.
- **Trusting the first host key seen** without asking: what stands in between on that first day would be trusted for
  good.
- **One tunnel for a whole sync**: fewer sign-ins, but a tunnel that breaks would fail every table after it, and tables
  fail alone today.
- **The `ssh` program**: the worker starts no programs, and its words would have to be read for reasons.

## Tests
- `services/acquire_worker/tests/test_tunnel.py`: against an SSH server beside it (`acquire_worker/ssh_testing.py`):
  bytes whole both ways, each reason, the guard, host keys of each kind, this machine's own SSH files unused, nothing
  named in a log.
- `services/acquire_worker/tests/test_openssh.py`: the same line and key on a real OpenSSH server where the machine has
  one (CI and the build server do): through to the database, nowhere else, and no shell, command or SFTP.
- `services/acquire_worker/tests/test_databases.py`: a real Postgres behind the SSH server, from the host key it shows
  to its rows in Bronze, and a server replaced under a source.
- `services/control_api/tests/test_database_sources.py`, `test_reauth.py`: the source's side, the password typed again,
  a key that could not be made, a source stopped once and mended; another organisation and a role that may not.
