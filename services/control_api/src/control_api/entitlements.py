"""Entitlements (SPEC §7.4, P3-T6b, ADR-0094): may this organisation run this version of a tool?

``Entitlements.can_run(ctx, tool_id, version)`` answers allow, or deny with a reason:

* ``not_activated``: the tool is not in the organisation's toolkit (ADR-0093);
* ``paused``: its activation is paused;
* ``outside_pin``: the version is not a release of the pinned minor (a pre-release never is);
* ``minutes_spent``: the organisation's runs used this month's sandbox minutes (P3-T7d2, ADR-0104, ``quota``).

The toolkit's answer comes from ``tool_activation`` and is kept in Redis for ``engine_bay.entitlement_cache_s``
seconds (60), under the tenant's prefix and the organisation's generation. A change to an activation bumps the
generation (``forget``), so the next check reads the table again instead of waiting for the cache to expire. A cache
that cannot be reached is skipped, never trusted: the table answers. The minutes are read fresh on every check that
the toolkit allows, never cached: they change with every run. control-api checks before it starts a run (409
``not-entitled``); the tool runner checks again in ``tools.prepare``, the check that counts (SPEC §7.5, step 1).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import quota
from control_api.activation import ADDON, PRIMARY, in_pin
from control_api.models import ToolActivation
from dcs_common.tenant import TenantContext

if TYPE_CHECKING:
    from control_api.config import ConfigRegistry
    from control_api.db import Database

log = logging.getLogger(__name__)

Reason = Literal["not_activated", "paused", "outside_pin", "minutes_spent"]
REASONS: Final[tuple[str, ...]] = get_args(Reason)
CACHE_S: Final = "engine_bay.entitlement_cache_s"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: Reason | None = None
    tier: Literal["PRIMARY", "ADDON"] | None = None
    pinned_version: str | None = None

    def dump(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def load(cls, raw: bytes | str | None) -> Decision | None:
        """A cached decision, or ``None`` when there is none or it is not one (it is then read again)."""
        if raw is None:
            return None
        try:
            doc = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(doc, dict) or set(doc) != {"allowed", "reason", "tier", "pinned_version"}:
            return None
        allowed, reason, tier, pin = doc["allowed"], doc["reason"], doc["tier"], doc["pinned_version"]
        if not isinstance(allowed, bool) or (pin is not None and not isinstance(pin, str)):
            return None
        if allowed != (reason is None) or (reason is not None and reason not in REASONS):
            return None
        if tier not in (PRIMARY, ADDON, None):
            return None
        return cls(allowed, reason, tier, pin)


def deny(reason: Reason) -> Decision:
    return Decision(False, reason)


async def decide(session: AsyncSession, org_id: uuid.UUID, tool_id: str, version: str) -> Decision:
    """The decision from ``tool_activation``, in a session scoped to the organisation."""
    found = (
        await session.scalars(
            select(ToolActivation).where(ToolActivation.org_id == org_id, ToolActivation.tool_id == tool_id)
        )
    ).first()
    if found is None:
        return deny("not_activated")
    if found.status != "active":
        return deny("paused")
    if not in_pin(version, found.pinned_version):
        return deny("outside_pin")
    return Decision(True, None, found.tier, found.pinned_version)  # type: ignore[arg-type]


# ---------------------------------------------------------------- the cache


class CacheUnavailableError(Exception):
    """The cache could not be reached; the message is the error's type, never a key or a value."""


class Cache(Protocol):
    async def get(self, key: str) -> bytes | None: ...

    async def set(self, key: str, value: str, ttl_s: int) -> None: ...

    async def incr(self, key: str) -> int: ...

    async def count(self, key: str, ttl_s: int) -> int:
        """One more in the window ``key`` names: the window starts at its first count and ends ``ttl_s`` later."""
        ...

    async def close(self) -> None: ...


class RedisCache:
    """Redis, with short timeouts: a check waits at most about a second for it before reading the table."""

    def __init__(self, url: str | None = None, *, client: Any = None) -> None:
        if client is None:
            from redis.asyncio import Redis

            client = Redis.from_url(url or "", socket_timeout=0.5, socket_connect_timeout=0.5)
        self._redis = client

    async def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        from redis.exceptions import RedisError

        try:
            return await getattr(self._redis, name)(*args, **kwargs)
        except (RedisError, OSError) as e:
            raise CacheUnavailableError(type(e).__name__) from None

    async def get(self, key: str) -> bytes | None:
        found = await self._call("get", key)
        return found if isinstance(found, bytes) else None

    async def set(self, key: str, value: str, ttl_s: int) -> None:
        await self._call("set", key, value, ex=ttl_s)

    async def incr(self, key: str) -> int:
        return int(await self._call("incr", key))

    async def count(self, key: str, ttl_s: int) -> int:
        from redis.exceptions import RedisError

        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(
                    key, ttl_s, nx=True
                )  # the first count starts the window; later ones never move it
                number, _ = await pipe.execute()
        except (RedisError, OSError) as e:
            raise CacheUnavailableError(type(e).__name__) from None
        return int(number)

    async def close(self) -> None:
        await self._redis.aclose()


@dataclass
class MemoryCache:
    """In-process, for tests and for a worker that runs alone: expiry by ``clock``."""

    clock: Callable[[], float] = time.monotonic
    values: dict[str, tuple[bytes, float | None]] = field(default_factory=dict)

    async def get(self, key: str) -> bytes | None:
        found = self.values.get(key)
        if found is None or (found[1] is not None and found[1] <= self.clock()):
            return None
        return found[0]

    async def set(self, key: str, value: str, ttl_s: int) -> None:
        self.values[key] = (value.encode(), self.clock() + ttl_s)

    async def incr(self, key: str) -> int:
        number = int(await self.get(key) or 0) + 1
        self.values[key] = (str(number).encode(), None)
        return number

    async def count(self, key: str, ttl_s: int) -> int:
        found = self.values.get(key)
        if found is None or (found[1] is not None and found[1] <= self.clock()):
            found = (b"0", self.clock() + ttl_s)
        number = int(found[0]) + 1
        self.values[key] = (str(number).encode(), found[1])
        return number

    async def close(self) -> None:
        return None


def generation_key(ctx: TenantContext) -> str:
    return f"{ctx.redis_prefix}ent:gen"


def decision_key(ctx: TenantContext, generation: int, tool_id: str, version: str) -> str:
    return f"{ctx.redis_prefix}ent:{generation}:{tool_id}@{version}"


# ---------------------------------------------------------------- the service


@dataclass
class Entitlements:
    db: Database  # the Control DB: control-api's app role, or the tool runner's
    config: ConfigRegistry
    cache: Cache

    async def can_run(self, ctx: TenantContext, tool_id: str, version: str) -> Decision:
        decision = await self.toolkit(ctx, tool_id, version)
        if decision.allowed and await self.minutes_spent(ctx):
            return deny("minutes_spent")
        return decision

    async def minutes_spent(self, ctx: TenantContext) -> bool:
        """Whether the organisation's runs used this month's sandbox minutes, read now (ADR-0104)."""
        allowed = await self.config.get_int(quota.QUOTA)
        async with self.db.org_tx(ctx.org_id, None) as session:
            return await quota.spent(session, ctx.org_id, allowed)

    async def toolkit(self, ctx: TenantContext, tool_id: str, version: str) -> Decision:
        """The toolkit's decision, from the cache or the table."""
        ttl = await self.config.get_int(CACHE_S)
        key: str | None = None
        if ttl > 0:
            try:
                # the generation first: a decision read from the table before a change is kept under the old one
                generation = int(await self.cache.get(generation_key(ctx)) or 0)
                key = decision_key(ctx, generation, tool_id, version)
                cached = Decision.load(await self.cache.get(key))
            except (CacheUnavailableError, ValueError) as e:
                log.warning("entitlement cache unavailable", extra={"error": type(e).__name__})
                key, cached = None, None
            if cached is not None:
                return cached
        async with self.db.org_tx(ctx.org_id, None) as session:
            decision = await decide(session, ctx.org_id, tool_id, version)
        if key is not None:
            try:
                await self.cache.set(key, decision.dump(), ttl)
            except CacheUnavailableError as e:
                log.warning("entitlement cache unavailable", extra={"error": type(e).__name__})
        return decision

    async def forget(self, ctx: TenantContext) -> None:
        """After an activation changes: the organisation's cached decisions are no longer read. When the cache
        cannot be reached, they expire on their own (``engine_bay.entitlement_cache_s``)."""
        try:
            await self.cache.incr(generation_key(ctx))
        except CacheUnavailableError as e:
            log.warning("entitlements not forgotten", extra={"error": type(e).__name__})
