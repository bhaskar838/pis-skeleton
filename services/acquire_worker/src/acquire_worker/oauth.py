"""An OAuth sign-in's code exchanged for tokens (P4-T5b, plan D4 and D5, ADR-0122): ``acquire.exchange_code``.

control-api never holds a code or a verifier in the clear past the request that brings it: the PKCE verifier was
sealed to this worker's transit key when the sign-in began, and the code is sealed the same way when the vendor sends
the owner back. Here both boxes are opened for the purposes the worker computes itself (the code for the source, the
verifier for the sign-in), so a box sealed for another source or sign-in never opens. The source must still be an
OAuth source of a connector this image ships whose spec names the provider.

The exchange is Authlib's (ADR-0004) on a session behind the egress guard: the provider's token host only, https,
public addresses, no redirects and no proxy. The app's client ID is a panel value and its secret a sealed panel secret,
which only this worker's login may read (Control migration 0020). The answer must be a bearer token
(``dcs_connector_sdk.oauth.token_set``); it is sealed with the tenant's key as the source's ``oauth_token``
credential, its access token's expiry in ``credential.expires_at`` for the token workflow (P4-T5c).

A regional provider's code is exchanged at the account's own server, which the callback named and both control-api and
this worker check against the provider's list, and the server is kept with the tokens for every refresh; the fields
the provider keeps (an account's API address) must fit their patterns (ADR-0130).

What goes back is a reason code (``code_refused``, ``app_refused``, ``app_missing``, ``unreachable``, ``vendor_error``,
``blocked_address``): never the vendor's words, which can echo the code, and no log line holds a code, a verifier,
a secret or a token. A request that cannot be honoured as it stands is ``SyncRefused``.

Where the deployment names the vendor simulator (``vendor_simulator_url``: dev and CI, ADR-0122 §8), every provider's
token endpoint is the simulator's and the app is the simulator's own; its host must be in ``acquire_private_hosts``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import requests
from authlib.integrations.base_client import OAuthError
from authlib.integrations.requests_client import OAuth2Session
from cryptography.hazmat.primitives.asymmetric import ec
from requests.adapters import BaseAdapter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from temporalio import activity

from acquire_worker.activities import check_org, refused, source_row
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import EXCHANGE_CODE_ACTIVITY
from acquire_worker.egress import EgressPolicy, GuardedAdapter, host_of
from acquire_worker.sources import OAUTH_CREDENTIAL, SourceConfigError, credential_aad, source_config
from control_api.config import ConfigRegistry
from control_api.config.catalog import oauth_client_id_key, oauth_client_secret_key
from control_api.db import Database
from control_api.models import Credential, TenantKey
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_connector_sdk import simulator
from dcs_connector_sdk.oauth import Provider, TokenAnswerError, TokenSet, load_providers, token_set
from dcs_connector_sdk.rest import ConnectorError
from dcs_contracts.connector_spec import oauth_auth
from dcs_contracts.workflows import (
    OAUTH_CODE_KIND,
    OAUTH_VERIFIER_KIND,
    READ_CHANNELS,
    ExchangeCodeInput,
    ExchangeCodeResult,
)
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import Vault, VaultIntegrityError, build_aad
from dcs_vault.transit import TransitBox, open_box

log = logging.getLogger(__name__)

TOKEN_TIMEOUT_S = 30
OAUTH_SECRETS = "electricals.oauth_"  # the panel secrets this worker's registry loads (ADR-0122)
AdapterFactory = Callable[[EgressPolicy], BaseAdapter]


def _now() -> datetime:
    return datetime.now(UTC)


def reason_for(error: str | None) -> str:
    """A token endpoint's OAuth error (RFC 6749 §5.2) as DCS's reason code."""
    if error == "invalid_grant":
        return "code_refused"
    if error in ("invalid_client", "unauthorized_client"):
        return "app_refused"
    return "vendor_error"


def token_session(
    provider: Provider,
    token_url: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str | None,
    policy: EgressPolicy,
    adapters: AdapterFactory,
) -> OAuth2Session:
    """Authlib's client for one exchange or refresh: every connection through ``adapters(policy)``, no proxy, no
    redirect."""
    session = OAuth2Session(
        client_id,
        client_secret,
        token_endpoint_auth_method=provider.token_auth_method,
        redirect_uri=redirect_uri,
    )
    adapter = adapters(policy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.trust_env = False
    session.max_redirects = 0
    return session


def call_token_endpoint(
    session: OAuth2Session, url: str, **body: str
) -> tuple[dict[str, Any] | None, str | None]:
    """POST to the token endpoint; the answer, or ``None`` and a reason code."""
    try:
        answer = session.fetch_token(url, timeout=TOKEN_TIMEOUT_S, **body)
    except OAuthError as exc:
        return None, reason_for(exc.error)
    except ConnectorError as exc:  # the egress guard refused the address before a byte was sent
        return None, exc.reason
    except (requests.ConnectionError, requests.Timeout):
        return None, "unreachable"
    except (requests.HTTPError, requests.TooManyRedirects, ValueError):
        return None, "vendor_error"
    finally:
        session.close()
    return dict(answer), None


async def store_tokens(
    db: Database,
    vault: Vault,
    tenant_id: str,
    org_id: uuid.UUID,
    source_id: uuid.UUID,
    key: Any,
    tokens: TokenSet,
) -> bool:
    """The tokens sealed with the tenant's key as the source's one ``oauth_token`` credential, replacing an earlier
    one in place (``rotated_at``), their expiry in ``expires_at``; whether one was replaced."""
    aad = credential_aad(tenant_id, OAUTH_CREDENTIAL, str(source_id))
    tkey = VaultTenantKey(tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
    sealed = await vault.seal(tkey, json.dumps(tokens.fields(), sort_keys=True).encode(), aad)
    async with db.org_tx(org_id, None) as s:
        earlier = await s.scalar(
            select(Credential.id).where(
                Credential.source_id == source_id, Credential.kind == OAUTH_CREDENTIAL
            )
        )
        stmt = insert(Credential).values(
            org_id=org_id,
            source_id=source_id,
            kind=OAUTH_CREDENTIAL,
            ciphertext=sealed.ciphertext,
            nonce=sealed.nonce,
            aad=sealed.aad,
            expires_at=tokens.expires_at,
        )
        await s.execute(
            stmt.on_conflict_do_update(
                index_elements=[Credential.source_id, Credential.kind],
                index_where=Credential.source_id.isnot(None),
                set_={
                    "ciphertext": stmt.excluded.ciphertext,
                    "nonce": stmt.excluded.nonce,
                    "aad": stmt.excluded.aad,
                    "expires_at": stmt.excluded.expires_at,
                    "rotated_at": _now(),
                },
            )
        )
    return earlier is not None


def call_refresh(
    session: OAuth2Session, url: str, refresh_token: str
) -> tuple[dict[str, Any] | None, str | None]:
    """A refresh grant at the token endpoint (RFC 6749 §6); the answer, or ``None`` and a reason code."""
    try:
        answer = session.refresh_token(url, refresh_token=refresh_token, timeout=TOKEN_TIMEOUT_S)
    except OAuthError as exc:
        return None, reason_for(exc.error)
    except ConnectorError as exc:
        return None, exc.reason
    except (requests.ConnectionError, requests.Timeout):
        return None, "unreachable"
    except (requests.HTTPError, requests.TooManyRedirects, ValueError):
        return None, "vendor_error"
    finally:
        session.close()
    return dict(answer), None


@dataclass
class OAuthActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_acquire
    vault: Vault
    config: ConfigRegistry  # panel values, and the OAuth app secrets only
    connectors: ConnectorRegistry
    transit: ec.EllipticCurvePrivateKey | None
    providers: Mapping[str, Provider] = field(default_factory=load_providers)
    adapters: AdapterFactory = GuardedAdapter  # tests answer from a stand-in token endpoint
    clock: Callable[[], datetime] = _now

    def all(self) -> list[Any]:
        return [self.exchange_code]

    def provider(self, provider_id: str) -> Provider | None:
        """A provider this image ships, at the vendor simulator when the deployment names one."""
        provider = self.providers.get(provider_id)
        if provider is not None and self.settings.vendor_simulator_url:
            return simulator.simulated(provider, self.settings.vendor_simulator_url)
        return provider

    def policy(self, url: str) -> EgressPolicy:
        """The one host a token call may reach: the provider's token endpoint."""
        host = host_of(url)
        private = {h.rstrip(".").lower() for h in self.settings.acquire_private_hosts}
        return EgressPolicy(frozenset({host}), frozenset({host} & private))

    async def app(self, provider: Provider) -> tuple[str, str] | None:
        """The provider's app on this deployment: its client ID and secret, or ``None`` when either is missing."""
        if self.settings.vendor_simulator_url:
            return simulator.CLIENT_ID, simulator.CLIENT_SECRET
        client_id = await self.config.get_str(oauth_client_id_key(provider.id))
        secret = await self.config.secret(oauth_client_secret_key(provider.id))
        return (client_id, secret) if client_id and secret else None

    @activity.defn(name=EXCHANGE_CODE_ACTIVITY)
    async def exchange_code(self, inp: ExchangeCodeInput) -> ExchangeCodeResult:
        context.tenant_id_var.set(inp.tenant_id)
        if self.transit is None:
            raise refused("this worker has no transit key")
        provider = self.provider(inp.provider)
        if provider is None:
            raise refused("not a provider this image ships")
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        async with self.db.org_tx(org_id, None) as s:
            await check_org(s, inp.org_id, inp.tenant_id)
            source = await source_row(s, inp.source_id)
            key = await s.get(TenantKey, org_id)
        if source.channel not in READ_CHANNELS or source.status == "deleted":
            raise refused("the source is not one DCS signs in to")
        shipped = self.connectors.of(source.channel, source.catalog_id)
        if shipped is None:
            raise refused("the source's connector is not shipped")
        try:
            config = source_config(source.config)
        except SourceConfigError as exc:
            raise refused(str(exc)) from None
        auth = oauth_auth(shipped.spec)
        if config.auth_type != "oauth2" or auth is None or auth["provider"] != provider.id:
            raise refused("the source does not sign in with this provider")
        if key is None:
            raise refused("the organisation has no tenant key")
        try:
            code = open_box(
                self.transit,
                TransitBox.from_text(inp.code_box),
                build_aad(inp.tenant_id, OAUTH_CODE_KIND, inp.source_id),
            ).decode()
            verifier = None
            if inp.verifier_box:
                verifier = open_box(
                    self.transit,
                    TransitBox.from_text(inp.verifier_box),
                    build_aad(inp.tenant_id, OAUTH_VERIFIER_KIND, inp.state_id),
                ).decode()
        except (VaultIntegrityError, UnicodeDecodeError):
            raise refused("the sign-in was not sealed to this worker for this source") from None
        if provider.pkce and verifier is None:
            raise refused("the provider takes PKCE and the sign-in holds no verifier")

        app = await self.app(provider)
        if app is None:
            return ExchangeCodeResult(False, "app_missing")
        try:  # an account's own server: its region's, which the callback named (ADR-0130), or its own host (ADR-0136)
            server = provider.server(inp.server or None)
        except ValueError:
            raise refused("the sign-in names a server the provider does not list") from None
        token_url = provider.token_url_for(server)
        named = {name: inp.callback.get(name, "") for name in provider.from_callback}
        if not all(provider.keep[name].fits(value) for name, value in named.items()):
            raise refused("the sign-in's callback names no account the provider keeps")
        session = token_session(
            provider, token_url, *app, inp.redirect_uri, self.policy(token_url), self.adapters
        )
        body = {**provider.token_params, "grant_type": "authorization_code", "code": code}
        if verifier is not None:
            body["code_verifier"] = verifier
        answer, reason = await asyncio.to_thread(call_token_endpoint, session, token_url, **body)
        del code, verifier, body
        if answer is not None and provider.exchange_grant is not None:  # Meta's long-lived token (ADR-0139)
            first = answer.get("access_token")
            if not isinstance(first, str) or not first:
                answer, reason = None, "vendor_error"
            else:
                grant = {"grant_type": provider.exchange_grant, provider.exchange_grant: first}
                answer, reason = await asyncio.to_thread(call_token_endpoint, session, token_url, **grant)
                del first, grant
        if answer is None:
            log.info("a code exchange was refused", extra={"provider": provider.id, "reason": reason})
            return ExchangeCodeResult(False, reason)
        try:
            tokens = token_set(answer, provider=provider, now=self.clock(), server=server, callback=named)
        except TokenAnswerError as exc:
            log.info("a token answer DCS cannot keep", extra={"provider": provider.id, "why": str(exc)})
            return ExchangeCodeResult(False, "vendor_error")

        earlier = await store_tokens(self.db, self.vault, inp.tenant_id, org_id, source_id, key, tokens)
        expires = tokens.expires_at.isoformat() if tokens.expires_at is not None else None
        return ExchangeCodeResult(True, rotated=earlier is not None, expires_at=expires)
