"""An OAuth source's tokens kept usable (P4-T5c, plan D5, ADR-0123): the activities ``TokenWorkflow`` runs.

* ``acquire.refresh_token``: opens the source's ``oauth_token`` credential and, when forced or when the access token
  expires within the panel's ``wheels.token_refresh_minutes``, exchanges the refresh token at the provider's token
  endpoint with Authlib, behind the egress guard (the token host only) and with the deployment's app, as the code
  exchange does. The new token set (``token_set``: a static refresh token kept, a rotating one replaced) is sealed in
  place of the old one. The vendor's ``invalid_grant`` is ``refused``: only a new sign-in helps. Anything else that
  fails is ``retry``.
* ``acquire.probe_token``: the connector's own cheap check (``CHECK``) with the stored access token, as a sync makes
  it; a 401 is ``refused``, any other refusal ``retry``. A paused source is not probed.

Both answer the panel's refresh-ahead and probe minutes too, which ``TokenWorkflow`` schedules by, and both answer
``gone`` when there is nothing to keep: the source deleted, not an OAuth source of a connector this image
ships, or no tokens. Like every activity of this worker they answer statuses and reason codes, never the vendor's
words, and no log line holds a token or the app's secret.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from temporalio import activity

from acquire_worker.activities import (
    SessionFactory,
    check_org,
    credential_row,
    open_fields,
    rate_override,
    source_row,
    vendor_base_url,
)
from acquire_worker.connectors import ConnectorRegistry, Shipped, ShippedDatabase, over_https
from acquire_worker.contracts import (
    PROBE_TOKEN_ACTIVITY,
    REFRESH_TOKEN_ACTIVITY,
    ProbeTokenResult,
    RefreshTokenInput,
    RefreshTokenResult,
    TokenStatus,
)
from acquire_worker.egress import guarded_session, policy_for
from acquire_worker.oauth import OAuthActivities, call_refresh, store_tokens, token_session
from acquire_worker.sources import OAUTH_CREDENTIAL, SourceConfigError, source_config
from control_api.models import TenantKey
from dcs_common import context
from dcs_connector_sdk.oauth import Provider, TokenAnswerError, TokenSet, token_set
from dcs_connector_sdk.ratelimit import BucketStore, Limiter, MemoryBuckets, limit
from dcs_connector_sdk.rest import RestConnector
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import oauth_auth
from dcs_contracts.workflows import READ_CHANNELS, TokenInput

log = logging.getLogger(__name__)

TOKEN_REFRESH_MINUTES: Final = "wheels.token_refresh_minutes"  # noqa: S105 - a panel key, not a secret
TOKEN_PROBE_MINUTES: Final = "wheels.token_probe_minutes"  # noqa: S105


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class _Held:
    """An OAuth source's tokens as opened for one activity."""

    shipped: Shipped | ShippedDatabase
    cls: type[RestConnector] | type[Warehouse]
    provider: Provider
    settings: dict[str, Any]
    status: str
    key: Any
    tokens: TokenSet
    fields: dict[str, str] = field(repr=False)
    per_second: float | None = None  # M-04's lower rate for the connector (ADR-0132)


def _iso(when: datetime | None) -> str | None:
    return when.isoformat() if when is not None else None


@dataclass
class TokenActivities:
    oauth: OAuthActivities  # the providers, the app, the token endpoint's policy and adapters, the stores
    sessions: SessionFactory = guarded_session  # the probe's connections; tests replay cassettes instead
    clock: Callable[[], datetime] = _now
    buckets: BucketStore = field(
        default_factory=MemoryBuckets
    )  # a probe spends the source's quota too (ADR-0126)

    def all(self) -> list[Any]:
        return [self.refresh_token, self.probe_token]

    @property
    def connectors(self) -> ConnectorRegistry:
        return self.oauth.connectors

    async def _held(self, token: TokenInput) -> _Held | None:
        """The source's tokens and what they are for; ``None`` when there is nothing to keep."""
        org_id, source_id = uuid.UUID(token.org_id), uuid.UUID(token.source_id)
        async with self.oauth.db.org_tx(org_id, None) as s:
            await check_org(s, token.org_id, token.tenant_id)
            source = await source_row(s, token.source_id)
            cred = await credential_row(s, org_id, source_id, OAUTH_CREDENTIAL)
            key = await s.get(TenantKey, org_id)
            per_second = await rate_override(s, source.catalog_id)
        if source.channel not in READ_CHANNELS or source.status == "deleted" or cred is None or key is None:
            return None
        shipped = self.connectors.of(source.channel, source.catalog_id)
        cls = None if shipped is None else over_https(shipped)
        if shipped is None or cls is None:
            return None
        try:
            config = source_config(source.config)
        except SourceConfigError:
            return None
        auth = oauth_auth(shipped.spec)
        if config.auth_type != "oauth2" or auth is None:
            return None
        provider = self.oauth.provider(auth["provider"])
        if provider is None:
            return None
        fields = await open_fields(
            self.oauth.vault, token.tenant_id, token.source_id, OAUTH_CREDENTIAL, key, cred
        )
        try:
            tokens = TokenSet.from_fields(fields, provider)
        except (KeyError, ValueError):
            log.warning("stored tokens DCS cannot read", extra={"source_id": token.source_id})
            return None
        return _Held(
            shipped, cls, provider, dict(config.settings), source.status, key, tokens, fields, per_second
        )

    async def _minutes(self) -> tuple[int, int]:
        """The panel's refresh-ahead and probe intervals, in minutes."""
        return (
            await self.oauth.config.get_int(TOKEN_REFRESH_MINUTES),
            await self.oauth.config.get_int(TOKEN_PROBE_MINUTES),
        )

    # ------------------------------------------------------------------------------------------------ refresh
    @activity.defn(name=REFRESH_TOKEN_ACTIVITY)
    async def refresh_token(self, inp: RefreshTokenInput) -> RefreshTokenResult:
        ahead, probe = await self._minutes()
        result = await self._refresh(inp, timedelta(minutes=ahead))
        return replace(result, ahead_minutes=ahead, probe_minutes=probe)

    async def _refresh(self, inp: RefreshTokenInput, ahead: timedelta) -> RefreshTokenResult:
        token = inp.token
        context.tenant_id_var.set(token.tenant_id)
        held = await self._held(token)
        if held is None:
            return RefreshTokenResult("gone")
        old = held.tokens
        now = self.clock()
        expires = _iso(old.expires_at)
        if not old.refresh_token:
            return RefreshTokenResult("fresh", expires_at=expires, can_refresh=False)
        if not inp.force and old.expires_at is not None and old.expires_at - now > ahead:
            return RefreshTokenResult("fresh", expires_at=expires)
        app = await self.oauth.app(held.provider)
        if app is None:
            return RefreshTokenResult("retry", "app_missing", expires)
        try:  # the regional server the account signed in at (ADR-0130)
            url = held.provider.token_url_for(old.token_server)
        except ValueError:  # a server this release no longer lists: only a new sign-in mends it
            return RefreshTokenResult("refused", "refresh_refused", expires)
        session = token_session(held.provider, url, *app, None, self.oauth.policy(url), self.oauth.adapters)
        answer, reason = await asyncio.to_thread(call_refresh, session, url, old.refresh_token)
        if answer is None:
            status: TokenStatus = "refused" if reason == "code_refused" else "retry"
            log.info("a token refresh was refused", extra={"provider": held.provider.id, "reason": reason})
            return RefreshTokenResult(status, "refresh_refused" if status == "refused" else reason, expires)
        try:
            new = token_set(answer, provider=held.provider, now=now, earlier=old)
        except TokenAnswerError as exc:
            log.info(
                "a refresh answer DCS cannot keep", extra={"provider": held.provider.id, "why": str(exc)}
            )
            return RefreshTokenResult("retry", "vendor_error", expires)
        del answer
        await store_tokens(
            self.oauth.db,
            self.oauth.vault,
            token.tenant_id,
            uuid.UUID(token.org_id),
            uuid.UUID(token.source_id),
            held.key,
            new,
        )
        return RefreshTokenResult(
            "refreshed", expires_at=_iso(new.expires_at), can_refresh=bool(new.refresh_token)
        )

    # -------------------------------------------------------------------------------------------------- probe
    @activity.defn(name=PROBE_TOKEN_ACTIVITY)
    async def probe_token(self, token: TokenInput) -> ProbeTokenResult:
        _, probe = await self._minutes()
        return replace(await self._probe(token), probe_minutes=probe)

    async def _probe(self, token: TokenInput) -> ProbeTokenResult:
        context.tenant_id_var.set(token.tenant_id)
        held = await self._held(token)
        if held is None:
            return ProbeTokenResult("gone")
        if held.status == "paused":
            return ProbeTokenResult("paused")
        cls = held.cls
        cfg = ResolvedConfig(
            held.settings, "oauth2", held.fields, vendor_base_url(self.oauth.settings, held.shipped)
        )
        session = limit(
            self.sessions(policy_for(cls, held.shipped.spec, cfg, self.oauth.settings.acquire_private_hosts)),
            Limiter.for_source(
                self.buckets,
                held.shipped.spec,
                tenant_id=token.tenant_id,
                source_id=token.source_id,
                per_second=held.per_second,
            ),
        )
        try:
            result = await asyncio.to_thread(cls(session, clock=self.clock).check, cfg)
        finally:
            session.close()
        if result.ok:
            return ProbeTokenResult("ok")
        if result.reason == "unauthorized":
            return ProbeTokenResult("refused", result.reason)
        return ProbeTokenResult("retry", result.reason)
