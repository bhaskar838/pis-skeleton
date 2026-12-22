# ADR-0126: Rate limits and resumable syncs
- Status: Accepted (P4-T6b). Amends ADR-0116 (the SDK's retrying session) and ADR-0117 (the extract activity). Builds
  on ADR-0118 (`rate_limit` in Connector Spec v1), ADR-0123 (the token probe). Amended by ADR-0128 (§1's override
  comes with M-04, P4-T2b)
- Date: 2026-12-20
- Spec references: §5.4 (the SDK's rate limiting and retries), §14.4 (vendor quotas); Phase 4 plan D8 and P4-T6b

## Context
Every connector's spec states a rate limit (`rate_limit`: `default_rps`, `burst`, `scope` credential or app, and a
`strategy` saying whether the vendor sends `Retry-After`). Until now nothing kept to it: dlt's session retried 429 and
5xx, but each worker on its own, without jitter (tenacity's `wait_exponential` has none), and never before the vendor
refused. Plan D8 asks for Redis token buckets per (connector, tenant, credential) and per connector app, `Retry-After`
honoured, backoff with jitter, and defaults from `spec()` that an operator may lower (M-04).

A sync that dies (a worker killed, a node lost) is retried by Temporal from the start: the extract read every chosen
stream again under a new batch. Nothing was registered twice, since only a completed attempt writes a manifest, but a
large source paid its whole read again. P4-T6b asks that a killed sync resume from its checkpoint, with no duplicates.

## Decision

### 1. The bucket
`dcs_connector_sdk.ratelimit` holds the arithmetic, pure (`step`): a bucket of `burst` tokens (else a second's worth,
at least one) that refills at the rate. A request *reserves* a token and waits until it is due, so callers that ask at
once queue in turn and none spins. A 429 *holds* the bucket: it is emptied for as long as the vendor asked
(`Retry-After`, else the backoff), and every request on that quota waits, on every worker. A property test checks the
promise: in any T seconds at most `burst + rate × T` requests start, whenever they ask.

The rate is the spec's; `Rate.of` takes a lower one (M-04's override, wired by P4-T2b; ADR-0128 §6) and never a higher one. The
key is whose quota a request spends: `scope: credential` (the default) is the source's credential, under the tenant's
Redis prefix (`t:<tenant>:rl:<connector>:<source>`); `scope: app` is DCS's app at the vendor, shared by every
organisation (`rl:app:<connector>`).

### 2. Redis, and without it
The SDK imports no Redis (the connector contract keeps it small). It holds `step` again in Lua (`BUCKET_SCRIPT`),
which reads Redis's clock, so every worker counts time alike; the acquire worker's `RedisBuckets` runs it. Its
integration test runs the script on a real Redis against `step`. With Redis out of reach a sync keeps to the rate in
its own process (`MemoryBuckets`), asks Redis again after 30 s, and logs once each way: a lost Redis never fails a
sync, and no request waits on a connection that will not come.

### 3. The retrying send
`Retrier` replaces dlt's retry on the session's `send` (dlt's `Client` still gives the session, its timeout and
connection pool, with its own retry set to one attempt). dlt's retry wraps the send where no token could be taken
per attempt, and its backoff has no jitter. The rules stay dlt's: 429, 5xx (returned, or raised by a response hook as
an `HTTPError` holding the response, as `rest`'s is), a refused or broken connection and a timeout are retried, five
attempts by default; `Retry-After` (seconds or an HTTP date) is honoured up to `max_delay_s` (300 s); otherwise the
wait is exponential with full jitter. Every attempt takes a token first. `strategy` describes the vendor; the rules
are the same for both, since a vendor that sends no `Retry-After` never has one honoured.

`ratelimit.limit(session, limiter, sleep=…)` puts a source's limiter on any session. The acquire worker puts one on
every session that reaches a vendor's API: the check route's, each sync's and the token probe's (ADR-0123), all on
the source's quota. A sync waits on its stop event (`Event.wait`), so a cancelled sync does not sit out a long hold.
The OAuth token endpoint is not the API's quota and is not limited.

### 4. Checkpoints
The extract stores each stream as soon as it is read (its landing file and Bronze parts, as before) and writes a
checkpoint beside them: `bronze/<source>/_checkpoints/batch=<batch>/<stream>.json`, with the stream's outcome, state
and stored tables, which is what the manifest will say of it (names, counts, hashes, the cursor, no record). Its
heartbeats name the streams done and the batch each was stored under (`done`). A failed stream is not checkpointed:
the next attempt reads it again. Nor is a stream that stored nothing (an empty one): a sync with nothing new writes
no manifest, and its checkpoints, locked, would outlive a batch nothing names (ADR-0117: nothing new keeps nothing);
a retry reads it again, at the cost of its one empty page.

A retried attempt reads the last heartbeat's `done` and believes a checkpoint only for an earlier attempt of the same
run (its batch is `uuid5(run, n)` for a smaller `n`), the same tenant, source, batch and stream, and only where its
URIs are that batch's own objects. One that cannot be read is skipped, and its stream read again. It reads only the
other streams.

Each attempt still writes under its own batch ID. A stream the killed attempt was storing when it died is read again
into the new prefix, never beside the parts it left there: the registry, the profiler and data-api read *every* part
under a `bronze_uri`, so a second reading under one prefix would register rows twice, or keep parts of a reading the
vendor's data has since changed. The new attempt's manifest names each finished stream where it was stored, so one
batch's manifest may name parts under an earlier attempt's prefix. The registry already accepts any `bronze_uri` in
the tenant's Bronze zone, and nothing reads a batch ID from a path. The attempt's clock is still the run's start, so
the window is the same for the resumed streams and the rest.

The integration test kills a sync after its first stream is stored. The next attempt asks the vendor only for the
other stream, and every row of the registered batch hashes equal to a sync of the same data read in one go.

## Consequences
- Each stored stream costs a small locked object (its checkpoint) beside the manifest; a resumed batch's parts may sit
  under two prefixes. Neither changes Ingestion Manifest v1 or what the registry reads.
- A stream resumes whole, never mid-stream: a vendor's pages are not all in cursor order, so a page is no safe
  checkpoint. A stream killed half read is read again.
- Heartbeats now carry the batch ID and the streams done (names and IDs, never values).
- dlt's own retry is no longer used; `default_session`'s arguments and the SDK's test helpers are unchanged.
- M-04's override (`per_second`) is the catalog entry's `rate_per_second`, which the acquire worker reads for a
  source's connector at every sync, check and probe (ADR-0132 §3).
