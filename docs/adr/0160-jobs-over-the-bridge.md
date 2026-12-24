# ADR-0160: Jobs over the Bridge
- Status: Accepted (P5-T3d1: the relay's half; P5-T3d2: the acquire worker's, §7). Builds on ADR-0157 (Bridge Protocol v1), ADR-0158 (the Bridge in the
  control plane) and ADR-0159 (the relay)
- Date: 2026-12-24
- Spec references: §4.1 (Bridge Relay), §5.9 (store and forward, outbound only), §8.8; Phase 5 plan D5

## Context
DCS has to ask a paired machine for data and get gigabytes back, over an office line that fails, from a machine that is
switched off at six, through a relay that is one of several and may be replaced while it reads. Nothing may be lost,
nothing may be taken twice, and a relay that someone breaks into must not be able to ask machines for things.

## Decision

### 1. A job is a row, and the worker's
The acquire worker writes a `bridge_job`: the serialized `Job`, for one agent, about one of its resources, with the most
bytes it may bring, `send_by` and `deadline`. The relay moves the row along. Its login can update how far a job has come
and nothing else: **it can neither make a job nor change what one asks for**. When the relay sends a job, whose it is,
about which resource and until when come from the row, and the message is checked against the protocol as an agent's are.

`waiting` → `sent` → `finished`, or `cancelled` by whoever wrote it. Postgres tells every replica when a job is written or
given up, on the channel that tells them about agents (`NOTIFY dcs_bridge`); the one that holds the agent's connection
acts. A replica that missed it looks again at the agent's next heartbeat after it can hear.

### 2. What the agent holds decides
On connecting, an agent names every job it has. For each the relay answers how far it got (`ChunkAck`), or that it may
forget it (`CancelJob`, `JobClosed`). A job sent before that the agent does not name is lost: it waits again and is sent as
the next attempt, whose pieces are apart from the last one's. After five attempts it ends as `failed`/`agent_error`: a job
that makes an agent fall over is not sent for ever.

Every step locks the agent's row and checks that this connection is still the agent's one connection. So two replicas
never move one agent's jobs.

An agent has at most four jobs, and one per resource: Tally answers one question at a time, and someone works on that
machine. The relay sends none before the first heartbeat, because that is where the agent says whether its owner has
paused it.

### 3. A piece is stored, then counted, then acknowledged
Pieces come in order, at most 2 MiB each. The relay checks a piece's hash, puts it in staging
(`staging/bridge-chunks/<tenant>/<job>/<attempt>/<number>`; the store checks the hash again), counts it in the Control DB,
and only then acknowledges it. The agent keeps what is not acknowledged, on its disk. Whatever fails in between, the
connection ends and the next one goes on from what was counted; the same piece twice is counted once. The relay does not
look inside a piece, and cannot read one back.

A job that brings more than its row allows is ended (`too_much_data`), and so is one whose pieces have a gap or a wrong
hash: that is a broken agent, and its connection ends with it.

Pieces are scratch, not Bronze: no Object Lock. The acquire worker reads them and deletes them; the staging prefix's
lifecycle rule removes what a failure leaves.

### 4. One message at a time
A connection handles what its agent sends in order, one message at a time, and each use of the object store or the
Control DB has 30 seconds. So a slow store slows that agent's sending (the stream's own flow control holds it back) and no
other agent's. Its heartbeats, and a revocation, wait behind the piece being stored: a minute at the very most, and then
the connection has ended anyway. An agent that does not read what it is sent for 30 seconds loses its connection.

### 5. A second way in: WebSocket
Some offices put a proxy in front of everything that ends HTTP/2 or refuses it. The same port also speaks HTTP/1.1 (chosen
in the TLS handshake, after the same certificate check), with the same calls at the same paths:
- `POST /bridge.v1.PairingService/Pair`, a serialized message each way; a refusal has gRPC's meaning as an HTTP status and
  the same `PairRefusal` in its body.
- `/bridge.v1.AgentService/Connect` as a WebSocket, one serialized message per binary frame; the close code is 4000 plus
  gRPC's code.

Everything behind it is the same code. A request with an `Origin` is refused: no web page speaks to the relay. A proxy that
opens TLS itself cannot carry the client's certificate, so an agent behind one cannot connect, and is not meant to.

### 6. Old jobs
The control worker's sweep deletes a job after `wheels.bridge_job_days` (30), once its deadline has passed.

### 7. The acquire worker's half
A source of channel `bridge` holds an adapter, a machine and one of its resources, and the adapter's settings; no address
and no credential, which stay on the machine. Its sync is the one `SyncSourceWorkflow` (one at a time, same runs, same
history), with a branch of its own: ask, wait, collect, hand over, remember, drop.
- **One job per run,** its ID made from the run's, so a retried step asks nothing twice. A run someone started is
  `run_now`: it does not wait for the machine's quiet hours. A revoked machine, or a resource its owner no longer offers,
  ends the run at once.
- **Waiting costs a sleep.** It has a task queue of its own (`acquire-bridge`, 500 at once in a process) and goes on
  through restarts of the worker. DCS gives up when the machine has not begun after `wheels.bridge_job_wait_hours` (12, and
  22 since ADR-0164), or not finished `wheels.bridge_job_run_hours` (24) after that, and says what it sees: `agent_offline`,
  `agent_paused`, `agent_busy`, `agent_revoked` or `timed_out`. Whichever writes the row first, the relay or the worker,
  stands.
- **Files, then the file pipeline.** Each part of an answer is one document: its pieces are checked against their hashes,
  unpacked no further than the part says, joined and checked again, then put in staging and made an upload by the control
  worker, as a drive's file is (ADR-0147, channel `bridge`). So Tally's exports are parsed, kept in landing, mapped and
  loaded exactly as when an owner uploads them. A part that is not what it says fails the run (`broken_answer`).
- **Remembered last.** What the next job is planned from (Tally's alteration IDs) goes into `sync_state` once the files
  have been handed over: a run that dies before asks for the same again.
- **Dropped always.** The last step ends the job if it still runs, and deletes its pieces, whatever happened before.
- **A reader per adapter** (`BridgeReader`: what to ask, what the parts are, what to remember) is the only part an adapter
  adds. Tally's comes with P5-T7b.

The most one read may bring (`wheels.bridge_job_max_gib`, 20) holds for what the relay stores and for what it unpacks to.

## Alternatives considered
- **A workflow of its own for machines:** two ways to sync one kind of thing: S-08, schedules, the "one at a time" rule and
  the run's history would each need both.
- **Waiting in the workflow, with timers and short looks:** a day of waiting is thousands of events in its history.
- **Tables' rows into Bronze here too:** they come with the `sql` adapter (Milestone C), through the connector SDK's writers.
- **Jobs over Redis or a queue:** another store to keep in step with the runs; Postgres already tells the replicas, and the
  row is what people look at when a sync fails.
- **The relay writes landing itself:** it would need the tenants' keys and the parsers' rules on the one server that faces
  the internet.
- **Presigned addresses, so that agents write to the object store:** one hop less, but a field for an address in the
  protocol (ADR-0157 has none), and a second host for offices to allow through their proxy.
- **One stream per job:** gRPC would do the flow control, but the WebSocket has one stream, and the two ways in would
  differ.

## Tests
- `services/bridge_relay`: the whole exchange on the loopback with the Control DB and the store in memory: order, resuming,
  the next attempt, giving up, a paused agent, too much data, a store or a database that is away, an agent that does not
  read; every case over gRPC, and the exchange over the WebSocket.
- `tests/bridge` (integration): a job written with the worker's login, sent over two connections, its pieces in a real
  object store under the keys `contracts/examples/bridge/staging.json` fixes for Go and Python.
- `tests/isolation`: neither login can do the other's part, or see another organisation's jobs and pieces.
- `services/acquire_worker`: the whole path on a real Control DB and object store with the relay's part played by its own
  login; pieces that are missing, changed, too large or no zstd at all, a small one that unpacks to 64 MB; the workflow
  through twelve restarts of its wait, and its pieces dropped after each kind of failure.

## Consequences
- The relay needs an S3 role that may only put objects under the staging prefix.
- A machine that stays off costs nothing: its job waits, unsent, until `send_by`.
