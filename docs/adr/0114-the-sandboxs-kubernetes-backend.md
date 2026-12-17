# ADR-0114: The sandbox's Kubernetes backend (a Job per run), tested on k3s
- Status: Accepted (P3-T7e2). Builds on ADR-0008 (tools run under gVisor), ADR-0086 (the launcher and its request
  shape), ADR-0087 (each run's own database login) and ADR-0113 (gVisor as Docker's runtime)
- Date: 2026-12-17
- Spec references: §7.5 (the sandbox); §15 (staging and production on Kubernetes, with a gVisor node pool); Phase 3
  plan P3-T7e and question 1 (the founder, 2026-12-12: the Kubernetes Job backend tested on a k3s on the build server;
  the full staging environment in P9)

## Context
ADR-0086's launcher runs each tool as Docker containers: compose, the build server and CI. §15 deploys staging and
production on Kubernetes, where tools run on a gVisor node pool and nothing holds a Docker socket. The tool runner
must not care which: it sends one `RunSpec` and reads the same events either way.

## Decision

### 1. The same request, the same events
`DCS_LAUNCHER_BACKEND=kubernetes` (default `docker`) makes the launcher a `KubeLauncher` (`runs_k8s.py`). Its routes,
its request (`RunSpec`, checked by the same `problems`), its NDJSON events (`accepted`, `started`, `line`, `exit` or
`error` with a stage), `GET /v1/runs/{id}/out` (a tar under `out/`), `DELETE`, the sweep and `/healthz` are the
Docker backend's. The tool runner, its plans and the ERI do not change. `DCS_LAUNCHER_K8S_*` say where the API is
(the pod's own service account by default), the namespace (`dcs-tools`), the RuntimeClass (`gvisor`), the node pool
(`K8S_NODE_SELECTOR`, `K8S_TOLERATIONS`) and the address the policy check must fail to reach (`K8S_EGRESS_PROBE`).
`kube.py` is the client: REST over `httpx` with the token read from its file on each call (projected tokens rotate),
logs followed as a stream, `exec` over a WebSocket (`v4.channel.k8s.io`, stdout only, success required). Errors are
the call and the status, never the API's message.

### 2. A run is a NetworkPolicy, a Secret and a Job
Each named `dcs-run-<key>` and labelled as the Docker backend's objects are (`dcs.launcher`, `dcs.run`), made in
that order and removed in reverse: the Job and its pod, the Secret, and the policy only once the pod is gone, so a
pod never outlives its policy. A run that fails or whose caller goes away is removed at once; a finished one after
`keep_s` if nobody fetched it; anything labelled with the launcher's instance that no run owns is swept at start and
then periodically.

- The Secret holds `request.json`, `drp.json` when the run has one, and the DSN when the run reads the database: the
  tool's `/dcs/in` (read-only files) and its one variable (`secretKeyRef`). Nothing of them is in the pod's spec.
- The Job: no retries (`backoffLimit: 0`), a deadline of the run's timeout plus `keep_s` plus five minutes in case the
  launcher is gone, then a TTL.
- The pod (`k8s.py`, read field by field by `test_k8s_shape.py`): `runtimeClassName: gvisor`; uid and gid 10001,
  non-root, seccomp `RuntimeDefault`; no service account token, no service links, no DNS server (`dnsPolicy: None`,
  nameserver `127.0.0.1`); `db` as a `hostAliases` entry with the address the launcher resolved. Three containers:
  - `policy` (an init container): an address outside the cluster (`1.1.1.1:443`) must stop answering within 20 s,
    else the pod fails and the tool never starts (stage `policy`). The namespace's default deny covers a pod from
    its birth; this proves it for each pod, before anything else runs.
  - `keeper`: the launcher's stdlib `sidecar.py`, holding. It mounts `/dcs/out` read-only so the launcher can read it
    after the tool ends (`exec`: `tar`).
  - `tool`: its image by digest and its own entrypoint, read-only root, no capabilities, no privilege gain, CPU and
    memory with requests equal to limits; `/dcs/in` read-only, `/dcs/out` a memory-backed `emptyDir` capped at the
    run's `out_mib`, a small `/tmp`, its own empty model directory read-only, a 16 MiB `/dev/shm`.

### 3. The network: the policy is the boundary
A pod is one network namespace for all its containers, so the Docker backend's relay (a sidecar that alone joins the
database's network) has no equivalent: a second namespace would be a second pod. The run's NetworkPolicy allows no
ingress and, when the run reads the database, egress to the database's address (`/32`) and port only; a run that
reads nothing gets no egress at all. The tool reaches the database directly, with its own login (ADR-0087), which
is what limits what it may do there, as behind the relay.

### 4. What differs from the Docker backend
- Kubernetes keeps a container's stdout and stderr as one stream: lines that are not protocol lines (from either)
  are counted as rejected, and their tail is `stderr_tail`.
- The process cap is the node's (`--pod-max-pids` on the kubelet, 256 on the build server's k3s): Kubernetes sets
  none per container. The keeper and the tool share the pod's IPC namespace.
- `oom_killed` comes from the tool's status (`OOMKilled`); a tool still running at its timeout has its pod deleted
  (exit 137, `timed_out`).

### 5. The cluster's side: `infra/k8s/sandbox.yaml`
The RuntimeClass `gvisor` (handler `runsc`); `dcs-tools`, where runs live, with Pod Security `restricted` enforced
(every run's pod meets it) and a policy denying every pod all traffic; `dcs-system`, where the launcher runs as the
service account `dcs-sandbox-launcher`. Its Role in `dcs-tools`: Jobs, Secrets and NetworkPolicies (create, delete,
list), pods (list, delete), their logs (get) and `exec` (get and create: older API servers authorise a WebSocket
exec as get, newer ones as create); a ClusterRole reads the one RuntimeClass by name. Nothing else: no pod but
through a Job, no other namespace, no nodes. `exec` reaches only run pods, the namespace's only pods. At start the
launcher reads its RuntimeClass and refuses to start if it is missing (or forbidden): a tool never runs without
gVisor.

### 6. k3s on the build server
`scripts/install_k3s.sh` installs k3s (v1.37.3+k3s1, containerd 2.3.7-k3s1 on the build server, 2026-12-17) without
ingress, load balancer, metrics or storage class, with `pod-max-pids=256`, applies the manifest and writes a
kubeconfig for the test user. k3s finds crun, nvidia and the WebAssembly shims by itself, never gVisor: `runsc` is
added to its containerd through `config-v3.toml.tmpl` (k3s's `base` template plus the runtime), using the
`containerd-shim-runsc-v1` that gVisor's apt package installs (ADR-0113). Measured there: a pod under `gvisor` sees
gVisor's kernel (`4.19.0-gvisor`) with k3s's systemd cgroup driver and no runsc options; containerd pulls by digest
from a loopback registry over HTTP with no registry config; kube-router (k3s's policy controller) accepts the
traffic a policy allows ahead of the Oracle image's `INPUT` reject, so no firewall rule was added. Idle, k3s holds
about 1.3 GB of the server's 12; it is stopped while the dev stack needs the two cores.

### 7. The test
`services/sandbox_launcher/tests/test_sandbox_k8s.py` runs where `DCS_TEST_KUBECONFIG` names a cluster (the build
server's gate; CI has none and skips it). It applies the manifest under its own namespaces, takes the service
account's token from the TokenRequest API and runs the launcher as that account. A hostile tool, pulled by digest
from a real registry, finds: gVisor's kernel; uid 10001, no capabilities; `/dcs/in`, the root and its model
directory read-only; no service account token; no outside address, cloud metadata, DNS, Kubernetes API, kubelet or
other port of the database's host; one variable, the DSN to `db`, and the database through it; `/dcs/out` capped,
and the image's own `/dcs/out` hidden. A memory bomb ends `oom_killed`, a sleeper its timeout, a digest the registry
lacks a `pull` error, a pool no node belongs to a `start` error, and a RuntimeClass the account may not read stops
the launcher. After each run nothing of it is left.

## Consequences
- Staging (P9) deploys the launcher in `dcs-system` with the tool runner beside it (the socket on a shared volume)
  and sets the backend; this ADR builds and tests the backend, not that deployment.
- What the Docker backend's relay added beyond the policy (a tool cannot see the database's own network) has no
  equivalent on Kubernetes: there the policy and the run's login are the boundary.
- A tool's stderr is no longer apart from its stdout on Kubernetes; the runner's outcomes do not read it.
- The build server now runs k3s beside Docker: the gate runs the Kubernetes test with `DCS_TEST_KUBECONFIG` set.
