# ADR-0159: The Bridge Relay
- Status: Accepted (P5-T3c). Builds on ADR-0010 (outbound-only mTLS), ADR-0157 (Bridge Protocol v1) and ADR-0158 (the
  Bridge in the control plane)
- Date: 2026-12-24
- Spec references: §4.1 (Bridge Relay), §5.9 (the Bridge Agent), §8.8 (Bridge Agent compromise), §12 (logs); Phase 5
  plan D5

## Context
The relay is the one DCS program that machines in clients' offices talk to, and it faces the whole internet. It decides
who an agent is, holds a connection to each of them for months, and has to let go of one the moment its owner says so.

## Decision

### 1. A Go program of its own (`services/bridge_relay`)
Replicas keep nothing: what they know is in the Control DB, and any of them can serve any agent. The image is one static
binary on an empty base, run as uid 10001 on a read-only root.

### 2. An agent is its certificate
Its only name is a URI, `spiffe://bridge.dcs-pis.app/org/<id>/agent/<id>`. The relay takes the organisation from there and
from nowhere else, and row-level security holds each transaction to it.
- **The agent CA** issues nothing but these: P-256 keys, for client authentication only, with nothing of the request in
  them but its key. Its own key is in AWS KMS in staging and production (`kms:GetPublicKey` and `kms:Sign` on that key
  are all the relay's role needs of AWS). A development stack makes itself a CA in a folder; the relay refuses that
  folder in staging and production.
- **A certificate is not enough.** Its SHA-256 must be the one the Control DB has for the agent, and the agent and its
  organisation active. So there is no revocation list, and a copy of an old certificate opens nothing.
- **Renewal** goes over the stream. The next certificate is kept in the Control DB before it is sent, and the current
  one stays good until the agent connects with the next: whichever side fails half way, the agent can still sign in.
  From then on the old one is refused.

### 3. The public side
TLS 1.3 and HTTP/2 only, no session tickets (a resumed session would skip the certificate check). The handshake is the
relay's own, before gRPC sees the connection: it has ten seconds. The relay's certificate comes from a public CA, so an
agent needs no root of DCS's to know it, and is read again when its files change. The load balancer passes TCP through
and must keep the clients' addresses, because pairing tries are counted by address.

### 4. Pairing
The request is read and its signature checked first. Then the try is counted, over every replica, before the code is
looked up, and given back if the code works: 10 an hour per address (panel; an IPv6 /64 is one address). An unknown, a used
and an expired code, and one of an organisation that is not active, get the same answer. Everything a code makes (the
agent, its certificate's fingerprint, the audit log's event) is one transaction, so a failed signature leaves the code
unused.

### 5. The one connection
After `Hello` the relay attaches the connection: `bridge_agent.connection_id`. A second connection of the same agent
takes its place and the first is told `REPLACED`. Every write an agent causes names its connection, and so tells the
relay how it stands. Postgres tells every replica when an agent's status or connection changes (ADR-0158); the replica
that holds the stream asks at once and ends it. A replica that cannot hear Postgres is not ready for new connections,
and asks about all of its agents when it hears again.

While the Control DB is away, open connections stay and new ones are refused.

A heartbeat is asked for every 20 seconds and three missed ones end the connection. What an agent says about itself is
limited to a few messages at once and one every 1.5 seconds after that, and a renewal counts as ten: each is a write to
the Control DB, or a signature in KMS. A connection also ends with its certificate.

`DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE` is added to the protocol (an addition before its first release): an agent of
a suspended organisation keeps what it holds and tries again in an hour, where `REVOKED` would have it wipe everything.

### 6. Panel values
The relay reads `platform_setting` itself, at most once a minute, and sends agents a new `Policy` when it changes. The
defaults come from the one catalog: `scripts/bridge_settings.py` writes them into the module and a test fails when they
are not current.

### 7. Logs
Lines have the shape and the redaction rules of every DCS service. `contracts/examples/bridge/redaction.json` keeps the
Python and the Go rules alike. A pairing code or an address is never logged.

## Alternatives considered
- **gRPC's own TLS:** simpler, but the WebSocket fallback (P5-T3d) shares the port and needs the choice after the
  handshake.
- **Short certificates and no database check:** a revoked agent would go on until its certificate ends.
- **A revocation list:** one more thing to publish and to forget; only the relay reads these certificates.
- **The relay behind an HTTP load balancer that ends TLS:** the certificate would arrive as a header anyone inside could
  write.

## Tests
- `services/bridge_relay`: real TLS and gRPC on the loopback, with the Control DB in memory: pairing and each refusal,
  another CA's certificate, TLS 1.2, revoking, replacing, renewing, floods, draining, a panic in one call. The KMS signer
  against a stand-in that signs as KMS does. All with the race detector.
- `tests/bridge` (integration): the same relay on a Control DB made by control-api's migrations: a code used by five
  machines at once pairs one, tries are counted exactly over two replicas, a revocation reaches the stream through
  Postgres, listening begins again after a lost connection. Then control-api lists the agents and its sweep writes the
  audit events the relay left.

## Consequences
- Deployments need a public name and certificate for the relay, a TCP load balancer that keeps addresses, and the agent
  CA: a KMS key and its certificate (P9's infrastructure).
- Replacing the agent CA means pairing every machine again unless both are trusted for a while. Its certificate should
  last ten years.
- `make dev` serves the relay on port 8443.
