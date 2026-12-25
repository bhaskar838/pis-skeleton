"""The rate limits' buckets in Redis (ADR-0126): the SDK's Lua script on a real Redis keeps to ``step``'s arithmetic,
every worker spends one quota, and a Redis out of reach leaves a sync limited in its own process."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from redis import Redis

from acquire_worker.buckets import RedisBuckets
from dcs_connector_sdk.ratelimit import Limiter, Rate, step

SLOW = Rate(0.001, 3)  # a token every 1000 s: the test's own time hardly refills it


@pytest.fixture
def client(redis_url: str) -> Iterator[Redis]:
    redis = Redis.from_url(redis_url)
    redis.flushdb()
    yield redis
    redis.close()


def asked(take: Callable[[], Sequence[float]]) -> tuple[Sequence[float], float]:
    """What the takes answered, and how long they took: a bucket refills meanwhile, by Redis's clock."""
    began = time.monotonic()
    return take(), time.monotonic() - began


def as_expected(waits: Sequence[float], expected: Sequence[float], took: float) -> bool:
    """Each wait is the one expected, or shorter by no more than the time the takes took on a busy machine."""
    return len(waits) == len(expected) and all(
        max(0.0, e - took) - 0.01 <= w <= e + 0.01 for w, e in zip(waits, expected, strict=True)
    )


@pytest.mark.integration
def test_the_script_keeps_to_steps_arithmetic(client: Redis) -> None:
    buckets = RedisBuckets(client)
    waits, took = asked(lambda: [buckets.take("t:t_ab:rl:shop:s1", SLOW) for _ in range(5)])
    expected, bucket = [], None
    for _ in range(5):
        bucket, wait = step(bucket, 0.0, SLOW)
        expected.append(wait)
    assert as_expected(waits, expected, took), (waits, took)  # 0, 0, 0, 1000, 2000
    assert not buckets.away


@pytest.mark.integration
def test_a_hold_empties_the_bucket_for_every_worker(client: Redis) -> None:
    one, two = RedisBuckets(client), RedisBuckets(client)  # two workers
    rate = Rate(10.0, 10)
    waits, took = asked(
        lambda: [one.take("rl:app:hubspot", rate, hold_s=30), two.take("rl:app:hubspot", rate)]
    )
    assert as_expected(waits, [0.0, 30.1], took), (waits, took)
    assert two.take("rl:app:other", rate) == 0.0  # another quota is another bucket


@pytest.mark.integration
def test_workers_that_ask_at_once_queue_in_turn(client: Redis) -> None:
    rate = Rate(4.0, 1)
    workers = [RedisBuckets(client) for _ in range(4)]
    with ThreadPoolExecutor(8) as pool:
        waits, took = asked(lambda: sorted(pool.map(lambda n: workers[n % 4].take("k", rate), range(8))))
    expected = [0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75]
    assert as_expected(waits, expected, took), (waits, took)  # by Redis's clock, whoever asks


@pytest.mark.integration
def test_a_bucket_expires_once_it_would_be_full(client: Redis) -> None:
    buckets, rate = RedisBuckets(client), Rate(2.0, 4)
    for _ in range(4):
        buckets.take("k", rate)
    ttl = client.pttl("k")
    assert 0 < ttl <= 3000  # four tokens at two a second, and a second's margin
    tokens, stamp = client.hmget("k", ["tokens", "stamp"])
    assert tokens is not None and float(tokens) == pytest.approx(0.0, abs=0.01) and stamp is not None


def test_a_redis_out_of_reach_limits_in_this_process(caplog: pytest.LogCaptureFixture) -> None:
    now = [100.0]
    buckets = RedisBuckets(Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=2), lambda: now[0])
    tried: list[float] = []
    script = buckets._script

    def counted(*args: Any, **kwargs: Any) -> Any:
        tried.append(now[0])
        return script(*args, **kwargs)  # nothing listens there

    buckets._script = counted  # type: ignore[assignment]
    limiter = Limiter(buckets, "k", Rate(1.0, 1))
    with caplog.at_level(logging.WARNING, logger="acquire_worker.buckets"):
        assert limiter.reserve() == 0.0
        assert limiter.reserve() == pytest.approx(1.0, abs=0.05)  # still limited, here
    assert buckets.away and tried == [100.0]  # asked once: the second went straight to this process
    now[0] += 31
    limiter.reserve()
    assert tried == [100.0, 131.0]  # asked again after AWAY_S
    warned = [r for r in caplog.records if r.name == "acquire_worker.buckets"]
    assert (
        len(warned) == 1 and getattr(warned[0], "reason", None) == "redis_unreachable"
    )  # once, not per request


@pytest.mark.integration
def test_redis_back_is_used_again(client: Redis) -> None:
    now = [0.0]
    buckets = RedisBuckets(client, lambda: now[0])
    buckets.away, buckets.retry_at = True, 10.0
    assert buckets.take("k", SLOW) == 0.0 and client.exists("k") == 0  # still away: this process's bucket
    now[0] = 11.0
    assert buckets.take("k", SLOW) == 0.0 and client.exists("k") == 1 and not buckets.away
