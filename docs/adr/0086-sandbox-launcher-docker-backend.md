# ADR-0086: The sandbox launcher, its one request shape and its Docker backend
- Status: Accepted (P3-T7a). Amends ADR-0008 for dev, CI and the build server: tools run as Docker containers there,
  under gVisor's `runsc` where the daemon has it (P3-T7e); staging and production keep ADR-0008's Kubernetes Jobs
- Date: 2026-12-12
- Spec references: §7.5 (the sandbox), §4.1; Phase 3 plan D4, D5, D6, question 1, P3-T7a

## Context
A tool is third-party code that reads one tenant's data. §7.5 asks for a sandbox it cannot leave: no network except
the tenant database, a read-only root, caps on CPU, memory, processes and time, its request and DRP snapshot in
`/dcs/in` and its result in `/dcs/out`. Plan D4 keeps the container runtime away from the worker that handles tenant
data: whatever can start containers through Docker's socket is root on the host in all but name. ADR-0034 learnt the
same lesson for restores. Kubernetes and gVisor come in P3-T7e; milestone A needs runs on Docker now.

## Decision

### 1. A service that holds the runtime and nothing else
`services/sandbox_launcher` serves one API on a Unix socket in the volume `launcher-sock`, which only the tool runner
(P3-T7b) mounts. In compose it runs as uid 0 (the Docker socket is root's) and gid 10001 (its own socket's group, the
tool runner's `group_add`), with no network, a read-only root, no capabilities, no privilege gain, no keys and no
Control DB. The daemon pulls tools itself, from the registry on `localhost:5000`. An import-linter contract forbids
it every other first-party package but `dcs_common` and `dcs_contracts`, and every database and cloud library.

- `POST /v1/runs`: one request, then the run's events as NDJSON until the tool ends.
- `GET /v1/runs/{run_id}/out`: a finished run's `/dcs/out` as a tar stream.
- `DELETE /v1/runs/{run_id}`: removes everything of the run, killing a tool that still runs.
- `GET /healthz`.

### 2. One request shape, checked before anything starts
A `RunSpec` holds these fields and nothing else; any other field is refused (422), so no request can add mounts,
environment, a command or a network:

- the run ID;
- the image by repository and digest, in the launcher's registry;
- limits (CPUs, memory, timeout, `/dcs/out` size), each at or under the launcher's ceilings, which are deployment
  settings (`DCS_LAUNCHER_*`) above the panel's compute caps that the runner applies first;
- `request`, a valid ToolRunRequest for the same run ID;
- `drp`, given exactly when the request names a DRP snapshot;
- `db`, optional: the run's own login (plan D6) for a host and port on the launcher's allowlist.

A refusal lists `path: rule` strings without values, and a 422 never echoes input (a password is a value too).
`max_runs` runs at once; the next answers 429. A run ID is taken until its run is removed (409).

### 3. A run is two containers, a network and two volumes (plan D5)
All are labelled with the launcher's instance and the run:

- **`-in` and `-out`**: tmpfs volumes, size-capped (`out` at the request's `out_mib`), owned by uid 10001, `nosuid`,
  `nodev` and `noexec`.
- **The sidecar**: the launcher's own stdlib script (`sidecar.py`) run with `python3 -I -c` in a plain Python
  image, as uid 10001, locked down like the tool. It holds both volumes for the run's whole life: a tmpfs volume
  lives only while a container mounts it, so `/dcs/out` must outlive the tool. When the run reads the database, the
  sidecar relays one port (at most 4 connections) to that one host, answering as `db` on the run's network; it also
  joins the databases' network (`dcs-pis_default`), which the tool never does. Its one line of output, `ready`, says
  it listens. The launcher waits for that line (30 s) before it writes `/dcs/in` and starts the tool; without it a
  tool can connect before the relay listens.
- **The run's network**: internal (no gateway, no route out; Docker 26+ forwards no DNS from it). Its only members
  are the tool and the sidecar. A run without database access has no network at all (`none`).
- **The tool**: its image by digest with its own entrypoint. It runs:
  - as uid 10001, with a read-only root, no capabilities and `no-new-privileges`;
  - with CPU, memory (no swap), 256 PIDs and 1024 open files;
  - with a 64 MiB `noexec` `/tmp`, a private IPC namespace and a 16 MiB `/dev/shm`;
  - with `/dcs/in` read-only and `/dcs/out` writable;
  - with `/dcs/models/<tool id>/<version>` read-only. This is SPEC §7.5's model store, stubbed as an empty tmpfs; the
    engine team's store fills it;
  - with one environment variable, the DSN `postgresql://<run login>@db:5432/<db>`, when the run reads the database;
  - with the runtime this host names: `runsc` (gVisor) where installed, otherwise the daemon's default.

### 4. A run's life
The launcher pulls the image by digest and makes the volumes, network and sidecar. It waits for the sidecar's line,
writes `request.json` (and `drp.json`) through it, then starts the tool. It streams:

- `accepted`;
- `started`;
- a `line` event for each protocol line on stdout (`dcs_contracts.parse_line`: progress and log lines, at most
  10,000; anything else is only counted);
- `exit`, with the code, whether the tool was killed at its timeout, whether it ran out of memory, the seconds, the
  rejected lines and the last 4 KiB of stderr.

A step the daemon fails ends the stream with `error` (stage and status, never the daemon's message, which can quote
a path or a reference) and the run is removed. A caller that goes away mid-run gets its run removed. A finished
run's `/dcs/out` waits for the caller for `keep_s` (10 min). Every minute a sweep removes runs nobody fetched and
anything labelled with this instance that no run owns (what an earlier process left); two launchers on one daemon
never sweep each other's runs. The launcher logs stages and statuses only: never a request, a line, stderr or a DSN.

### 5. Tested from inside the tool
Unit tests run the API against a fake Engine API that records every call, at 99% coverage. The integration test runs
on a real daemon:

- a hostile busybox tool, built, pushed to a real `registry:2` and run by digest;
- a stand-in database on its own network.

The tool's probes, as it reports them in `/dcs/out`, show:

- what it holds: uid 10001, no capabilities, one variable, its request, and the database through `db`;
- what it cannot write: its root, `/dcs/in`, its models, or more than its `/dcs/out` cap;
- what it cannot reach: the internet, the metadata address, DNS, the Docker socket, or the database directly.

The test then checks that a tool past its timeout is killed, and that every run leaves nothing labelled behind.

## Alternatives considered
- **The tool runner mounts the Docker socket** (plan D4's rejected option): the service holding tenant credentials
  would be root on the host.
- **`docker cp` into and out of the tool container, without a sidecar**: a tmpfs volume dies with its last
  container, so `/dcs/out` would be gone when the tool exits. A disk-backed volume would put tenant results on the
  host's disk. The database relay needs a second member of the run's network anyway.
- **A proxy image (socat, HAProxy)**: another image to pin, pull and trust. The stdlib script runs in the Python
  image the platform already uses, and the launcher ships its source.
- **Bind mounts from a host directory**: host paths shared between the launcher and the daemon, on disk, and no size
  cap.
- **Polling a healthcheck for the sidecar**: seconds of latency per run. The ready line arrives as soon as it listens.

## Consequences
- The tool runner (P3-T7b) makes the run's login, calls the launcher, reads `/dcs/out` and removes the run. It must
  treat every event field as the tool's output: `stderr_tail` and the lines can carry anything a tool prints.
- P3-T7e adds gVisor on the build server and in CI (`DCS_LAUNCHER_RUNTIME=runsc`, the same test with
  `DCS_TEST_LAUNCHER_RUNTIME=runsc`) and the Kubernetes backend behind the same request shape.
- The model store is a stub until the engine team brings one; the path and its read-only mount are fixed now.
- A daemon older than API 1.45 (Docker 26) is refused at start: older ones forward DNS from internal networks.
- Amended by P3-T7b2b: every volume mount is `NoCopy`. Without it Docker copied an image's `/dcs/out` (files,
  owner and mode) into the empty output volume, so an image could fill it before its tool ran, and the tool
  base image's root-owned directory left it unwritable for uid 10001 (ADR-0088 §7).
