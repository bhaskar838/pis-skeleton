# ADR-0113: gVisor on the build server and in CI
- Status: Accepted (P3-T7e1). Builds on ADR-0008 (tools run under gVisor) and ADR-0086 (the launcher's Docker
  backend, whose `runtime` setting this puts to use). P3-T7e2 adds the Kubernetes Job backend on k3s
- Date: 2026-12-17
- Spec references: §7.5 (the sandbox: "gVisor"); §15 (staging's gVisor node pool); Phase 3 plan P3-T7e and question 1
  (the founder, 2026-12-12: gVisor as the Docker runtime on the build server and in CI, so every tool run there is
  under gVisor; the full staging environment in P9)

## Context
ADR-0008 runs every tool under gVisor: a tool's system calls reach gVisor's own kernel (the Sentry), not the host's.
ADR-0086 gave the Docker backend a `runtime` setting (`runc` or `runsc`) but every run so far, on the build server and
in CI, used `runc`, so the host kernel was one bug away from a tool. No staging exists yet (P3-Q1). The founder chose
gVisor as Docker's runtime on the build server and in CI now, so the sandbox's tests prove it under gVisor long before
P9 deploys a cluster.

## Decision

### 1. Installing it
`scripts/install_gvisor.sh` installs `runsc` from gVisor's apt repository, whose packages apt checks against gVisor's
signing key, and registers it with Docker (`runsc install` adds it under `runtimes` in `/etc/docker/daemon.json` and
keeps everything else there). Docker reloads its runtimes on SIGHUP, so containers keep running. `GVISOR_VERSION`
pins a release. It is idempotent. CI runs it before the services' integration tests; the build server runs it once.
gVisor's default platform (systrap) needs no KVM, so it runs on the ARM build server and GitHub's x86 runners alike.

The apt repository is the one way in. Since July 2026 gVisor no longer serves a lone `runsc` binary under
`releases/release/latest` (it answers 404): `runsc` now needs helper binaries in a `gvisor-bin/` folder beside it,
and `runsc install` stopped fetching missing ones at the end of September 2026. The apt package ships `runsc`,
`containerd-shim-runsc-v1` (P3-T7e2's containerd uses it) and `/usr/bin/gvisor-bin/` together. On the build server
(Ubuntu 26.04, arm64, 2026-12-17) it installed release-20261214.0. Ubuntu's `needrestart` may restart Docker during
the install itself when Docker uses a library apt upgraded, so the script runs when no test or stack does.

### 2. What runs under it
The tool's container. The sidecar (ADR-0086 §2: the launcher's own stdlib script, which holds the run's volumes and
relays one database port) keeps `runc`: it runs the launcher's code only, never a tool's.

A tool reaches the sidecar as `db` through an `/etc/hosts` entry, not Docker's DNS. Docker answers names on a
user-defined network at `127.0.0.11`, which it redirects with iptables rules inside the container's network
namespace; gVisor's own network stack never passes through them, so under `runsc` no name resolves (the build
server, 2026-12-17: every tool that read the database failed to find it). Once the sidecar runs, the launcher reads
its address on the run's network (`GET /containers/{id}/json`) and creates the tool with `ExtraHosts:
["db:<address>"]`; a sidecar with no address there fails the run at stage `sidecar`. The DSN is unchanged, and the
same entry serves `runc`. A tool now has no DNS at all under gVisor: under `runc` it could resolve `db` only.

### 3. A launcher never runs tools without the runtime it names
`DCS_LAUNCHER_RUNTIME` stays deployment-owned (ADR-0011 §3: it describes the host). At start the launcher asks the
daemon which runtimes it has (`GET /info`) and refuses to start when the one it names is missing: a host set to
`runsc` that lost gVisor would otherwise run tools on the host kernel without anyone noticing. `/healthz` reports the
runtime. Compose defaults to `runc` (a developer's laptop); the build server's stack sets `runsc`.

### 4. Proving it
The sandbox's own test (`test_sandbox_docker.py`, a hostile tool) and the tool runner's end-to-end runs
(`test_runs_docker.py`) take the runtime from `DCS_TEST_LAUNCHER_RUNTIME`; CI and the build server set `runsc`. The
hostile tool now also reads `/proc/version`: under gVisor it gets gVisor's own kernel release (`4.19.0-gvisor` in
release-20261214.0; older releases said `4.4.0`), never the host's, and under `runc` the host's. The test compares it
with the host's release, not with a release gVisor may change: it fails if a tool that should be under gVisor ran
on the host kernel, and if one that should not was. Every other
probe (no egress, no metadata service, no DNS, uid 10001, no capabilities, read-only root, the `/dcs/out` cap) keeps
its expected answer under both runtimes.

## Consequences
- A tool's system calls cost more under gVisor; the reference tools (Python, DuckDB, a Postgres client) need nothing
  gVisor lacks. A tool that does is refused by its contract test, which runs in the same sandbox (ADR-0111).
- A developer's laptop can still run `runc`; the launcher says so in `/healthz`.
- P3-T14's sandbox security suite runs under gVisor wherever these tests do. One attack ends differently there: a
  fork bomb. Under `runc` the kernel refuses a fork past the process cap (EAGAIN). Under gVisor a tool's processes
  live in gVisor's kernel, and each costs it about two host threads or processes, which count against the same cap:
  at 256 (and 512) gVisor itself stops there and the whole sandbox ends with exit code 2 (a `tool_error`), and with
  a cap of 1024 the memory cap ends it first (measured on the build server, 2026-12-17). The bomb never runs past the
  cap either way; the suite asserts each runtime's ending.
- P3-T7e2 adds the Kubernetes Job backend (RuntimeClass `gvisor`, a deny-all egress NetworkPolicy, the node pool),
  tested on a k3s on the build server; staging (P9) runs that backend.
