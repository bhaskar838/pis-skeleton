"""The rate limits' buckets in Redis (plan D8, ADR-0126): the SDK's ``BUCKET_SCRIPT`` on the shared Redis, so every
acquire worker spends one quota alike, by Redis's clock. With Redis out of reach a sync keeps to the rate in this
process (the SDK's ``MemoryBuckets``), and Redis is asked again only after ``AWAY_S``, so no request waits on a
connection that will not come. Logged once when it goes and once when it is back; never a failed sync.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from redis import Redis
from redis.exceptions import RedisError

from dcs_connector_sdk.ratelimit import BUCKET_SCRIPT, MemoryBuckets, Rate

log = logging.getLogger(__name__)
TIMEOUT_S = 2.0
AWAY_S = 30.0


class RedisBuckets:
    def __init__(self, client: Redis, clock: Callable[[], float] = time.monotonic) -> None:
        self._script = client.register_script(BUCKET_SCRIPT)
        self.clock = clock
        self.local = MemoryBuckets()
        self.away = False
        self.retry_at = 0.0

    @classmethod
    def from_url(cls, url: str) -> RedisBuckets:
        return cls(Redis.from_url(url, socket_timeout=TIMEOUT_S, socket_connect_timeout=TIMEOUT_S))

    def take(self, key: str, rate: Rate, hold_s: float = 0.0) -> float:
        if self.away and self.clock() < self.retry_at:
            return self.local.take(key, rate, hold_s)
        try:
            wait = float(self._script(keys=[key], args=[repr(rate.per_second), rate.burst, repr(hold_s)]))
        except (RedisError, ValueError):
            if not self.away:
                log.warning("rate limits kept in this process", extra={"reason": "redis_unreachable"})
            self.away, self.retry_at = True, self.clock() + AWAY_S
            return self.local.take(key, rate, hold_s)
        if self.away:
            log.info("rate limits back in Redis")
            self.away = False
        return wait
