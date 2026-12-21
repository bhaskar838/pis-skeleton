"""Rate limits and retries (plan D8, ADR-0126): a token bucket per quota the vendor counts, and the retrying send that
takes a token before every attempt.

* ``Rate``: tokens a second and the bucket's size, from the connector's ``spec()`` (``rate_limit``), never above it:
  a lower rate (M-04's override) may replace it, a higher one never does.
* ``bucket_key``: whose quota a request spends. ``scope: credential`` (the default) is the source's own credential,
  under the tenant's prefix; ``scope: app`` is DCS's app at the vendor, shared by every organisation.
* ``step``: the bucket's arithmetic, pure. A request reserves a token and waits until it is due, so callers that ask at
  once queue in order and none spins. A 429 *holds* the bucket: it empties for as long as the vendor asked
  (``Retry-After``, else the backoff), and every request on that quota waits, on every worker.
* ``BUCKET_SCRIPT``: ``step`` in Lua, for Redis (the acquire worker's store; the SDK imports no Redis). It reads Redis's
  clock, so every worker counts time alike. ``MemoryBuckets`` is the same in one process (tests, and the worker's
  fallback when Redis is out of reach).
* ``Retrier``: replaces dlt's retry on the session's ``send``. dlt's backoff has no jitter, and its retry wraps the send
  where no token could be taken per attempt. The rules are dlt's: 429, 5xx (returned, or raised as an ``HTTPError``
  holding the response, as ``rest``'s hook does), a refused or broken connection and a timeout are retried;
  ``Retry-After`` (seconds or an HTTP date) is honoured, capped at ``max_delay_s``; otherwise the backoff is
  exponential with full jitter. ``strategy`` in the spec says what the vendor sends; the rules are the same for both:
  a vendor that sends no ``Retry-After`` simply never gets one honoured.
"""

from __future__ import annotations

import email.utils
import math
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import requests
from requests.exceptions import ChunkedEncodingError

from dcs_contracts.connector_spec import ConnectorSpec, RateLimit

RETRY_STATUS = frozenset({429, *range(500, 600)})
RETRY_EXCEPTIONS: tuple[type[Exception], ...] = (
    requests.ConnectionError,
    requests.Timeout,
    ChunkedEncodingError,
)
Sleep = Callable[[float], object]

# Redis: KEYS[1] the bucket; ARGV tokens a second, the bucket's size, and the seconds to hold it (0: take a token).
# Returns the seconds the caller waits, as text (Redis would cut a Lua number to an integer). Keep it equal to `step`.
BUCKET_SCRIPT = """
local rate, burst, hold = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local kept = redis.call('HMGET', KEYS[1], 'tokens', 'stamp')
local tokens, stamp = tonumber(kept[1]), tonumber(kept[2])
if tokens == nil or stamp == nil then
  tokens, stamp = burst, now
end
if now > stamp then
  tokens = math.min(burst, tokens + (now - stamp) * rate)
  stamp = now
end
local wait = 0
if hold > 0 then
  tokens = math.min(tokens, -hold * rate)
else
  tokens = tokens - 1
  if tokens < 0 then
    wait = -tokens / rate
  end
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'stamp', tostring(stamp))
redis.call('PEXPIRE', KEYS[1], math.ceil((burst - tokens) / rate * 1000) + 1000)
return tostring(wait)
"""


@dataclass(frozen=True)
class Rate:
    per_second: float
    burst: int

    @classmethod
    def of(cls, limit: RateLimit, per_second: float | None = None) -> Rate:
        """The spec's rate, or a lower one (an operator's override); the bucket holds ``burst``, else a second's."""
        spec_rps = float(limit["default_rps"])
        rps = spec_rps if per_second is None or per_second <= 0 else min(per_second, spec_rps)
        return cls(rps, limit.get("burst") or max(1, math.ceil(rps)))


def bucket_key(connector_id: str, limit: RateLimit, *, tenant_id: str, source_id: str) -> str:
    """Whose quota a source's requests spend: its credential's (under the tenant's prefix) or DCS's app's."""
    if limit.get("scope", "credential") == "app":
        return f"rl:app:{connector_id}"
    return f"t:{tenant_id}:rl:{connector_id}:{source_id}"


@dataclass(frozen=True)
class Bucket:
    tokens: float
    stamp: float  # seconds, on the store's clock


def step(bucket: Bucket | None, now: float, rate: Rate, hold_s: float = 0.0) -> tuple[Bucket, float]:
    """The bucket after a request (``hold_s`` 0: take a token) or a hold, and the seconds the caller waits."""
    tokens, stamp = (float(rate.burst), now) if bucket is None else (bucket.tokens, bucket.stamp)
    if now > stamp:
        tokens = min(float(rate.burst), tokens + (now - stamp) * rate.per_second)
        stamp = now
    if hold_s > 0:
        return Bucket(min(tokens, -hold_s * rate.per_second), stamp), 0.0
    tokens -= 1
    return Bucket(tokens, stamp), (-tokens / rate.per_second if tokens < 0 else 0.0)


class BucketStore(Protocol):
    def take(self, key: str, rate: Rate, hold_s: float = 0.0) -> float:
        """``step`` on the bucket at ``key``; the seconds the caller waits."""
        ...


class MemoryBuckets:
    """The buckets in this process, under a lock."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.buckets: dict[str, Bucket] = {}
        self._lock = threading.Lock()

    def take(self, key: str, rate: Rate, hold_s: float = 0.0) -> float:
        with self._lock:
            self.buckets[key], wait = step(self.buckets.get(key), self.clock(), rate, hold_s)
        return wait


@dataclass(frozen=True)
class Limiter:
    """One quota: its store, key and rate."""

    store: BucketStore
    key: str
    rate: Rate

    def reserve(self) -> float:
        return self.store.take(self.key, self.rate)

    def hold(self, seconds: float) -> None:
        if seconds > 0:
            self.store.take(self.key, self.rate, seconds)

    @classmethod
    def for_source(
        cls,
        store: BucketStore,
        spec: ConnectorSpec,
        *,
        tenant_id: str,
        source_id: str,
        per_second: float | None = None,
    ) -> Limiter:
        """A source's quota: the connector's ``rate_limit`` (or a lower ``per_second``) under the spec's scope."""
        rate_limit = spec["rate_limit"]
        key = bucket_key(spec["connector"], rate_limit, tenant_id=tenant_id, source_id=source_id)
        return cls(store, key, Rate.of(rate_limit, per_second))


def retry_after(response: requests.Response, now: Callable[[], float] = time.time) -> float | None:
    """``Retry-After`` in seconds (a number or an HTTP date), or ``None`` when absent, unreadable or past."""
    header = (response.headers.get("Retry-After") or "").strip()
    if not header:
        return None
    if header.isdigit():
        seconds = float(int(header))
    else:
        try:
            moment = email.utils.parsedate_to_datetime(header)
        except (TypeError, ValueError):
            return None
        seconds = moment.timestamp() - now()
    return seconds if seconds > 0 else None


class Retrier:
    """A session's ``send``: a token before every attempt, then the attempt, retried by dlt's rules (module doc)."""

    def __init__(
        self,
        send: Callable[..., requests.Response],
        *,
        attempts: int,
        backoff: float,
        max_delay_s: float,
        limiter: Limiter | None = None,
        sleep: Sleep = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.send = send
        self.attempts = max(1, attempts)
        self.backoff = backoff
        self.max_delay_s = max_delay_s
        self.limiter = limiter
        self.sleep = sleep
        self.jitter = jitter

    def backoff_s(self, attempt: int) -> float:
        """Full jitter: anywhere up to the exponential step, never past ``max_delay_s``."""
        ceiling = min(self.max_delay_s, self.backoff * 2 ** (attempt - 1))
        return self.jitter() * ceiling if ceiling > 0 else 0.0

    def _wait(self, seconds: float) -> None:
        if seconds > 0:
            self.sleep(seconds)

    def __call__(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        attempt = 0
        while True:
            attempt += 1
            if self.limiter is not None:
                self._wait(self.limiter.reserve())
            try:
                response = self.send(request, **kwargs)
            except RETRY_EXCEPTIONS:
                if attempt >= self.attempts:
                    raise
                self._wait(self.backoff_s(attempt))
                continue
            except requests.HTTPError as exc:  # a response hook's (``rest._raise``): its response decides
                if exc.response is None or exc.response.status_code not in RETRY_STATUS:
                    raise
                if attempt >= self.attempts:
                    raise
                response = exc.response
            else:
                if response.status_code not in RETRY_STATUS or attempt >= self.attempts:
                    return response
            after = retry_after(response)
            wait = min(after, self.max_delay_s) if after is not None else self.backoff_s(attempt)
            if response.raw is not None:  # back to the pool (a replayed answer has no connection)
                response.close()
            if response.status_code == 429 and self.limiter is not None:
                self.limiter.hold(wait)  # the next reservation waits it out, here and on every worker
            else:
                self._wait(wait)


def limit(session: requests.Session, limiter: Limiter, *, sleep: Sleep | None = None) -> requests.Session:
    """Every attempt of the session's requests takes a token from ``limiter``; ``sleep`` (an ``Event``'s ``wait``,
    say) is how it waits. A session without the SDK's ``Retrier`` gets one that tries once."""
    send = vars(session).get("send")
    if not isinstance(send, Retrier):
        send = Retrier(session.send, attempts=1, backoff=0, max_delay_s=0)
        session.send = send  # type: ignore[method-assign]
    send.limiter = limiter
    if sleep is not None:
        send.sleep = sleep
    return session
