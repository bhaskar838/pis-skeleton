"""The webhook intake's own rules, without a database (ADR-0127): a body past the cap is refused by its declared
length or while it streams in, and the rate is per source and per minute, let through when Redis is away."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.requests import Request

from control_api import hooks
from control_api.entitlements import CacheUnavailableError, MemoryCache
from control_api.state import AppState
from dcs_common.problem import ProblemError

HOOK = hooks.Hook(
    org_id=uuid.uuid4(), tenant_id="t_abc", source_id=uuid.uuid4(), header="X-Shop-Signature", takes=True
)


def request(chunks: list[bytes], length: int | None = None) -> Request:
    headers = [] if length is None else [(b"content-length", str(length).encode())]
    scope: dict[str, Any] = {"type": "http", "method": "POST", "path": "/", "headers": headers}
    pending = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)
    ]

    async def receive() -> dict[str, Any]:
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    return Request(scope, receive)


async def test_a_body_that_fits_is_read_whole() -> None:
    assert await hooks.read_body(request([b"a" * 600, b"b" * 424], length=1024), 1) == b"a" * 600 + b"b" * 424


async def test_a_declared_length_past_the_cap_is_refused_before_a_byte_is_read() -> None:
    read: list[bytes] = []

    async def never() -> AsyncGenerator[bytes, None]:
        read.append(b"x")
        yield b"x"

    req = request([], length=1025)
    req.stream = never  # type: ignore[method-assign]
    with pytest.raises(ProblemError) as caught:
        await hooks.read_body(req, 1)
    assert caught.value.status == 413
    assert read == []


async def test_a_body_without_a_length_is_refused_once_it_passes_the_cap() -> None:
    with pytest.raises(ProblemError) as caught:
        await hooks.read_body(request([b"a" * 1000, b"b" * 25]), 1)
    assert caught.value.status == 413


def state_with(cache: object) -> AppState:
    return cast(AppState, SimpleNamespace(cache=cache))


async def test_the_rate_counts_each_source_in_its_minute() -> None:
    now = [1_000_020.0]
    state = state_with(MemoryCache(clock=lambda: now[0]))
    other = hooks.Hook(HOOK.org_id, HOOK.tenant_id, uuid.uuid4(), HOOK.header, True)

    assert [await hooks.within_rate(state, HOOK, 2, now[0]) for _ in range(3)] == [True, True, False]
    assert await hooks.within_rate(state, other, 2, now[0])

    now[0] += 60
    assert await hooks.within_rate(state, HOOK, 2, now[0])


class DeadCache:
    async def count(self, key: str, ttl_s: int) -> int:
        raise CacheUnavailableError("ConnectionError")


async def test_redis_away_lets_every_hook_through() -> None:
    state = state_with(DeadCache())
    assert all([await hooks.within_rate(state, HOOK, 1, 0.0) for _ in range(5)])
