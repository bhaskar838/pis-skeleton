"""Entitlements without a database (P3-T6b, ADR-0094): decisions as the cache keeps them, the cache's expiry and
generations, a cache that cannot be reached, and Redis through fakeredis. The month's sandbox minutes, read fresh
after the toolkit allows (P3-T7d2, ADR-0104)."""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from control_api import entitlements, quota
from control_api.entitlements import (
    CacheUnavailableError,
    Decision,
    Entitlements,
    MemoryCache,
    RedisCache,
    decision_key,
    generation_key,
)
from dcs_common.tenant import TenantContext

A = TenantContext(uuid.UUID("0190a000-0000-7000-8000-00000000000a"), "t_aaaaaaaaaa")
B = TenantContext(uuid.UUID("0190a000-0000-7000-8000-00000000000b"), "t_bbbbbbbbbb")
ALLOWED = Decision(True, None, "PRIMARY", "1.4")


def test_a_decision_survives_the_cache_and_junk_is_not_one() -> None:
    for decision in (ALLOWED, Decision(True, None, "ADDON", "0.1"), entitlements.deny("paused")):
        assert Decision.load(decision.dump()) == decision
        assert Decision.load(decision.dump().encode()) == decision
    for junk in (
        None,
        "",
        "nope",
        "[]",
        '{"allowed": true}',
        '{"allowed": true, "reason": "paused", "tier": null, "pinned_version": null}',  # allowed with a reason
        '{"allowed": false, "reason": null, "tier": null, "pinned_version": null}',  # denied without one
        '{"allowed": false, "reason": "broke", "tier": null, "pinned_version": null}',
        '{"allowed": "yes", "reason": null, "tier": null, "pinned_version": null}',
        '{"allowed": true, "reason": null, "tier": "GOLD", "pinned_version": "1.4"}',
        '{"allowed": true, "reason": null, "tier": "PRIMARY", "pinned_version": 1.4}',
        '{"allowed": true, "reason": null, "tier": "PRIMARY", "pinned_version": "1.4", "extra": 1}',
    ):
        assert Decision.load(junk) is None, junk


def test_keys_are_the_tenants() -> None:
    assert generation_key(A) == "t:t_aaaaaaaaaa:ent:gen"
    assert (
        decision_key(A, 3, "ref.revenue_by_month", "1.2.3")
        == "t:t_aaaaaaaaaa:ent:3:ref.revenue_by_month@1.2.3"
    )
    assert decision_key(B, 3, "ref.revenue_by_month", "1.2.3").startswith("t:t_bbbbbbbbbb:")


async def test_the_memory_cache_expires_and_counts() -> None:
    now = [100.0]
    cache = MemoryCache(clock=lambda: now[0])
    await cache.set("k", "v", 60)
    assert await cache.get("k") == b"v"
    now[0] += 59.9
    assert await cache.get("k") == b"v"
    now[0] += 0.1
    assert await cache.get("k") is None
    assert [await cache.incr("g"), await cache.incr("g")] == [1, 2]
    now[0] += 10**6
    assert await cache.get("g") == b"2"  # a generation never expires


class FakeDb:
    @contextlib.asynccontextmanager
    async def org_tx(self, org_id: uuid.UUID, user_id: uuid.UUID | None) -> AsyncIterator[Any]:
        assert user_id is None
        yield org_id  # the "session" decide is given


class FakeConfig:
    def __init__(self, ttl: int, minutes: int = 3000) -> None:
        self.ttl = ttl
        self.minutes = minutes

    async def get_int(self, key: str) -> int:
        assert key in (entitlements.CACHE_S, quota.QUOTA)
        return self.ttl if key == entitlements.CACHE_S else self.minutes


class DeadCache:
    async def get(self, key: str) -> bytes | None:
        raise CacheUnavailableError("ConnectionError")

    async def set(self, key: str, value: str, ttl_s: int) -> None:
        raise CacheUnavailableError("ConnectionError")

    async def incr(self, key: str) -> int:
        raise CacheUnavailableError("ConnectionError")

    async def count(self, key: str, ttl_s: int) -> int:
        raise CacheUnavailableError("ConnectionError")

    async def close(self) -> None:
        return None


@pytest.fixture
def minutes(monkeypatch: pytest.MonkeyPatch) -> dict[Any, Any]:
    """Whether each organisation used its month's minutes (none has); each read is counted under ``"reads"``."""
    spent: dict[Any, Any] = {"reads": 0}

    async def fake_spent(session: Any, org_id: uuid.UUID, allowed: int) -> bool:
        assert (
            session == org_id and allowed == 3000
        )  # the panel's quota, in a session scoped to the organisation
        spent["reads"] += 1
        return bool(spent.get(org_id, False))

    monkeypatch.setattr(quota, "spent", fake_spent)
    return spent


@pytest.fixture
def decided(monkeypatch: pytest.MonkeyPatch, minutes: dict[Any, Any]) -> list[tuple[uuid.UUID, str, str]]:
    """Each time the table is read: the organisation, tool and version; it allows everything."""
    calls: list[tuple[uuid.UUID, str, str]] = []

    async def decide(session: Any, org_id: uuid.UUID, tool_id: str, version: str) -> Decision:
        assert session == org_id  # read in a session scoped to the organisation
        calls.append((org_id, tool_id, version))
        return ALLOWED

    monkeypatch.setattr(entitlements, "decide", decide)
    return calls


def service(cache: Any, ttl: int = 60) -> Entitlements:
    return Entitlements(FakeDb(), FakeConfig(ttl), cache)  # type: ignore[arg-type]


async def test_the_months_minutes_are_read_on_every_check_the_toolkit_allows(
    decided: list[tuple[uuid.UUID, str, str]], minutes: dict[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ents = service(MemoryCache())
    assert await ents.can_run(A, "ref.x", "1.4.2") == ALLOWED
    minutes[A.org_id] = (
        True  # A's runs used the month's minutes: refused at once, though the toolkit's is cached
    )
    assert await ents.can_run(A, "ref.x", "1.4.2") == entitlements.deny("minutes_spent")
    assert await ents.can_run(B, "ref.x", "1.4.2") == ALLOWED  # B's are its own
    assert len(decided) == 2 and minutes["reads"] == 3
    minutes[A.org_id] = False  # a new month
    assert await ents.can_run(A, "ref.x", "1.4.2") == ALLOWED

    async def paused(session: Any, org_id: uuid.UUID, tool_id: str, version: str) -> Decision:
        return entitlements.deny("paused")

    monkeypatch.setattr(entitlements, "decide", paused)
    minutes[B.org_id] = True
    reads = minutes["reads"]
    assert await ents.can_run(B, "ref.y", "1.0.0") == entitlements.deny(
        "paused"
    )  # the toolkit's reason first
    assert minutes["reads"] == reads  # and the minutes not read at all
    assert entitlements.deny("minutes_spent").reason in entitlements.REASONS


async def test_a_decision_is_read_once_until_the_organisation_changes(
    decided: list[tuple[uuid.UUID, str, str]],
) -> None:
    now = [0.0]
    cache = MemoryCache(clock=lambda: now[0])
    ents = service(cache)
    assert await ents.can_run(A, "ref.x", "1.4.2") == ALLOWED
    assert await ents.can_run(A, "ref.x", "1.4.2") == ALLOWED
    assert len(decided) == 1
    assert await cache.get(decision_key(A, 0, "ref.x", "1.4.2")) == ALLOWED.dump().encode()
    await ents.can_run(A, "ref.x", "1.4.3")  # another version, another decision
    await ents.can_run(B, "ref.x", "1.4.2")  # another organisation, its own
    assert len(decided) == 3
    await ents.forget(A)  # A's toolkit changed: A's decisions are read again, B's stay
    await ents.can_run(A, "ref.x", "1.4.2")
    await ents.can_run(B, "ref.x", "1.4.2")
    assert decided[3:] == [(A.org_id, "ref.x", "1.4.2")]
    now[0] += 60  # and expire
    await ents.can_run(B, "ref.x", "1.4.2")
    assert len(decided) == 5


async def test_no_cache_when_the_panel_says_zero(decided: list[tuple[uuid.UUID, str, str]]) -> None:
    cache = MemoryCache()
    ents = service(cache, ttl=0)
    for _ in range(3):
        assert await ents.can_run(A, "ref.x", "1.4.2") == ALLOWED
    assert len(decided) == 3 and cache.values == {}


async def test_a_cached_junk_value_is_read_again(decided: list[tuple[uuid.UUID, str, str]]) -> None:
    cache = MemoryCache()
    await cache.set(decision_key(A, 0, "ref.x", "1.4.2"), '{"allowed": true}', 60)
    assert await service(cache).can_run(A, "ref.x", "1.4.2") == ALLOWED
    assert len(decided) == 1


async def test_a_cache_out_of_reach_is_skipped_never_trusted(
    decided: list[tuple[uuid.UUID, str, str]], caplog: pytest.LogCaptureFixture
) -> None:
    ents = service(DeadCache())
    with caplog.at_level(logging.WARNING, logger="control_api.entitlements"):
        for _ in range(2):
            assert await ents.can_run(A, "ref.x", "1.4.2") == ALLOWED
        await ents.forget(A)
    assert len(decided) == 2  # the table answers every time
    messages = [r.getMessage() for r in caplog.records]
    assert "entitlement cache unavailable" in messages and "entitlements not forgotten" in messages
    assert all(getattr(r, "error", None) == "CacheUnavailableError" for r in caplog.records)


async def test_redis_keeps_decisions_for_their_seconds() -> None:
    client = FakeAsyncRedis()
    cache = RedisCache(client=client)
    await cache.set("t:t_aaaaaaaaaa:ent:0:ref.x@1.4.2", ALLOWED.dump(), 60)
    assert await cache.get("t:t_aaaaaaaaaa:ent:0:ref.x@1.4.2") == ALLOWED.dump().encode()
    assert 0 < await client.ttl("t:t_aaaaaaaaaa:ent:0:ref.x@1.4.2") <= 60
    assert await cache.get("missing") is None
    assert [await cache.incr("g"), await cache.incr("g")] == [1, 2]
    assert await client.ttl("g") == -1  # no expiry
    await cache.close()


async def test_a_count_keeps_its_window_from_the_first_count() -> None:
    client = FakeAsyncRedis()
    cache = RedisCache(client=client)
    assert [await cache.count("w", 60) for _ in range(3)] == [1, 2, 3]
    assert 0 < await client.ttl("w") <= 60
    await client.expire("w", 5)
    assert await cache.count("w", 60) == 4
    assert await client.ttl("w") <= 5  # a later count never moves the window's end
    await cache.close()


async def test_a_count_in_memory_starts_again_when_its_window_ends() -> None:
    now = [100.0]
    cache = MemoryCache(clock=lambda: now[0])
    assert [await cache.count("w", 60) for _ in range(2)] == [1, 2]
    now[0] = 159.0
    assert await cache.count("w", 60) == 3
    now[0] = 160.0
    assert await cache.count("w", 60) == 1


async def test_redis_errors_become_one_error_that_names_their_type() -> None:
    class Broken:
        async def get(self, key: str) -> None:
            raise RedisConnectionError("connection refused at redis://secret@host")

        async def incr(self, key: str) -> None:
            raise OSError("no route")

    cache = RedisCache(client=Broken())
    with pytest.raises(CacheUnavailableError) as got:
        await cache.get("k")
    assert str(got.value) == "ConnectionError" and got.value.__cause__ is None
    with pytest.raises(CacheUnavailableError, match=r"^OSError$"):
        await cache.incr("k")
