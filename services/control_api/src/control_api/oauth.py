"""The OAuth broker (P4-T5b, plan D5, ADR-0004, ADR-0122): an API source signs in at its vendor.

* ``GET /v1/oauth/{provider}/start?source_id=`` (``sources:write``): the source is one of the organisation's API sources
  whose auth type is ``oauth2`` and whose connector names this provider. An ``oauth_state`` row (Control migration
  0020) binds the sign-in to the organisation, the person, the source and the provider for ten minutes. The state
  the vendor carries is that row's ID with the same bindings and the expiry, signed (HMAC-SHA256 under the
  deployment's ``oauth_state_secret``). Where the provider takes PKCE, the verifier is sealed to the acquire worker's
  transit key the moment it is made and only the box is kept: control-api cannot open it. The answer is the vendor's
  sign-in address, which the web app sends the browser to.
* ``GET /v1/oauth/callback?state=&code=`` (``sources:write``): the vendor sent the owner to the web app's
  ``/oauth/callback``, which calls this with the owner's own session. A state whose signature fails, that names
  another organisation or another person, or whose row is gone is ``oauth-state-invalid``, the same answer each time,
  so a forged or borrowed state learns nothing. Then an expired one is ``oauth-state-expired`` and one used before
  ``oauth-state-used``: each state is marked used in the transaction that reads it, before the code goes anywhere.
  The vendor's own refusal (``error=access_denied``) is ``oauth-denied``, with the error if OAuth defines it. Else
  the code is sealed to the transit key and ``ExchangeCodeWorkflow`` (queue ``acquire``) exchanges it, with the
  verifier's box, and stores the tokens as the source's ``oauth_token`` credential; control-api waits for it. A source
  that needed a new sign-in (``needs_reauth``, ``error``) is active again.
* Audit: ``source.oauth_started`` (provider, how many scopes), ``source.credential_stored`` (kind ``oauth_token``),
  ``source.oauth_refused`` (why); never a code, a state, a verifier or a token, and no log line holds one either.
* A refusal after the state is known to be the caller's carries ``source_id``, so the web app returns to the source.
* Once the tokens are stored, the source's ``TokenWorkflow`` (P4-T5c, ADR-0123) is signalled, or started: it keeps them
  usable from then on.
* Where the deployment names the vendor simulator (dev and CI, ADR-0122 §8), every provider's sign-in page is the
  simulator's and the app is the simulator's own: the panel's app is a real vendor's.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, cast

from sqlalchemy import delete, select

from control_api import audit, reauth, source_schedules
from control_api.config.catalog import oauth_app_id_key, oauth_client_id_key
from control_api.connectors import MENDABLE, _not_shipped, _read_source, released, transit_recipient
from control_api.deps import OrgContext
from control_api.models import OAuthState
from control_api.schemas import OAuthStartOut, SourceOut
from control_api.sources import _source, _summaries
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_connector_sdk import simulator
from dcs_connector_sdk.oauth import Provider, authorize_url, challenge_of, new_verifier, scopes_for
from dcs_contracts.connector_spec import ConnectorSpec, is_database
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    EXCHANGE_CODE_WORKFLOW,
    OAUTH_CODE_KIND,
    OAUTH_TOKEN_KIND,
    OAUTH_VERIFIER_KIND,
    ExchangeCodeInput,
    ExchangeCodeResult,
)
from dcs_vault import build_aad
from dcs_vault.transit import seal_to

log = logging.getLogger(__name__)

STATE_TTL: Final = timedelta(minutes=10)
EXCHANGE_WAIT: Final = timedelta(seconds=30)
STATE_VERSION: Final = "v1"
STATE_INFO: Final = b"dcs:v1:oauth-state|"
MAX_STATE: Final = 1024
MAX_CODE: Final = 2048
# RFC 6749 §4.1.2.1's error codes: the only words of the vendor's that are repeated, and only as a code.
VENDOR_ERRORS: Final = frozenset(
    {
        "access_denied",
        "invalid_request",
        "unauthorized_client",
        "unsupported_response_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
    }
)


def _now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------------------------------------ the state
@dataclass(frozen=True)
class StateClaims:
    state_id: uuid.UUID
    org_id: uuid.UUID
    user_id: uuid.UUID
    source_id: uuid.UUID
    provider: str
    expires: int  # Unix seconds


class StateError(Exception):
    def __init__(self, kind: Literal["invalid", "expired"]) -> None:
        super().__init__(kind)
        self.kind = kind


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(key: bytes, payload: str) -> bytes:
    return hmac.new(key, STATE_INFO + payload.encode(), hashlib.sha256).digest()


def sign_state(key: bytes, claims: StateClaims) -> str:
    """``v1.<claims>.<signature>``, base64url: what the vendor carries back."""
    body = json.dumps(
        {
            "e": claims.expires,
            "n": claims.state_id.hex,
            "o": claims.org_id.hex,
            "p": claims.provider,
            "s": claims.source_id.hex,
            "u": claims.user_id.hex,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    payload = _b64(body.encode())
    return f"{STATE_VERSION}.{payload}.{_b64(_mac(key, payload))}"


def read_state(key: bytes, text: str) -> StateClaims:
    """The claims of a state this deployment signed; ``StateError("invalid")`` for anything else. Expiry is the
    caller's to judge, after it has checked who the state is for."""
    if not text or len(text) > MAX_STATE:
        raise StateError("invalid")
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != STATE_VERSION:
        raise StateError("invalid")
    try:
        mac = _unb64(parts[2])
        if not hmac.compare_digest(mac, _mac(key, parts[1])):
            raise StateError("invalid")
        doc = json.loads(_unb64(parts[1]))
        return StateClaims(
            uuid.UUID(hex=doc["n"]),
            uuid.UUID(hex=doc["o"]),
            uuid.UUID(hex=doc["u"]),
            uuid.UUID(hex=doc["s"]),
            str(doc["p"]),
            int(doc["e"]),
        )
    except (ValueError, KeyError, TypeError):
        raise StateError("invalid") from None


def state_key(state: AppState) -> bytes:
    secret = state.settings.oauth_state_secret.get_secret_value()
    if not secret:
        raise ProblemError(
            503, slug="oauth-unavailable", detail="Signing in to apps is not set up on this deployment yet."
        )
    return secret.encode()


def _invalid() -> ProblemError:
    return ProblemError(
        400, slug="oauth-state-invalid", detail="This sign-in is not one DCS started for you. Start it again."
    )


# ------------------------------------------------------------------------------------------------- start
def _provider(state: AppState, provider_id: str) -> Provider:
    provider = state.oauth_providers.get(provider_id)
    if provider is None:
        raise not_found()
    if state.settings.vendor_simulator_url:
        return simulator.simulated(
            provider, state.settings.vendor_simulator_url, state.settings.vendor_simulator_public_url or None
        )
    return provider


async def _client_id(state: AppState, provider: Provider) -> str:
    if state.settings.vendor_simulator_url:
        return simulator.CLIENT_ID
    return await state.config.get_str(oauth_client_id_key(provider.id))


async def _app_id(state: AppState, provider: Provider) -> str | None:
    """DCS's app ID for a provider whose sign-in page takes one (Amazon's application ID, ADR-0137); ``None`` for any
    other, and at the vendor simulator, whose page is OAuth's own."""
    if provider.app_id_param is None:
        return None
    return await state.config.get_str(oauth_app_id_key(provider.id))


async def app_ready(state: AppState, provider: Provider) -> bool:
    """Whether DCS's app for the provider is set up on this deployment: its client ID, and its app ID where the
    sign-in page takes one. A provider whose vendor approves the app first (``vendor_approval``) is set up only once
    it has, so until then its sources wait for the vendor (ADR-0137)."""
    if not await _client_id(state, provider):
        return False
    return provider.app_id_param is None or bool(await _app_id(state, provider))


def _not_oauth() -> ProblemError:
    return ProblemError(
        409, slug="not-an-oauth-source", detail="This source does not sign in with this app's sign-in page."
    )


async def start(state: AppState, ctx: OrgContext, provider_id: str, source_id: uuid.UUID) -> OAuthStartOut:
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to connect sources."
        )
    provider = _provider(state, provider_id)
    key = state_key(state)
    recipient = transit_recipient(
        state.settings
    )  # the code goes to the worker sealed: refuse before anything
    client_id = await _client_id(state, provider)
    now = _now()
    state_id = uuid.UUID(bytes=secrets.token_bytes(16), version=4)
    expires = now + STATE_TTL
    redirect_uri = state.settings.oauth_redirect_uri
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _read_source(session, ctx, source_id)
        if source.config.get("auth_type") != "oauth2":
            raise _not_oauth()
        version = await released(session, source.catalog_id or "")
        if version is None:
            raise _not_shipped()
        spec = cast(ConnectorSpec, version.spec)
        if not any(a["type"] == "oauth2" and a.get("provider") == provider.id for a in spec["auth"]):
            raise _not_oauth()
        if not await app_ready(state, provider):  # after the source: another org's is 404 whatever is set up
            if provider.vendor_approval:
                raise ProblemError(
                    503,
                    slug="oauth-awaiting-approval",
                    detail=f"{provider.title} has not approved DCS's app yet: its sources wait until it has.",
                )
            raise ProblemError(
                503,
                slug="oauth-app-missing",
                detail=f"DCS's {provider.title} app is not set up on this deployment yet.",
            )
        if is_database(
            spec
        ):  # its tables are found once DCS may look: what it asks for never depends on them
            chosen = list(provider.connector_scopes.get(version.connector_id, {}))
        else:
            chosen = list(source.config.get("streams") or []) or [
                s["name"] for s in spec["streams"] if s["default"]
            ]
        scopes = scopes_for(provider, version.connector_id, chosen)
        server = _account_server(provider, source.config)
        verifier_box = None
        challenge = None
        if provider.pkce:
            verifier = new_verifier()
            challenge = challenge_of(verifier)
            aad = build_aad(ctx.tenant_id, OAUTH_VERIFIER_KIND, str(state_id))
            verifier_box = seal_to(recipient, verifier.encode(), aad).to_text()
            del verifier
        await session.execute(
            delete(OAuthState).where(OAuthState.org_id == ctx.org_id, OAuthState.expires_at < now)
        )
        session.add(
            OAuthState(
                id=state_id,
                org_id=ctx.org_id,
                user_id=ctx.user.id,
                source_id=source.id,
                provider=provider.id,
                verifier_box=verifier_box,
                redirect_uri=redirect_uri,
                expires_at=expires,
            )
        )
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.oauth_started",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source.id),
            details={"provider": provider.id, "scopes": len(scopes)},
        )
    signed = sign_state(
        key, StateClaims(state_id, ctx.org_id, ctx.user.id, source_id, provider.id, int(expires.timestamp()))
    )
    url = authorize_url(
        provider,
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=signed,
        scopes=scopes,
        challenge=challenge,
        endpoint=provider.authorize_url_for(server),
        app_id=await _app_id(state, provider),
    )
    return OAuthStartOut(authorize_url=url, expires_at=expires)


def _account_server(provider: Provider, config: Mapping[str, Any]) -> str | None:
    """The account's own host for a provider whose accounts each have one (Shopify's shop, ADR-0136), from the
    source's settings, as an https origin; ``None`` for any other provider. A source that names none, or one the
    provider does not take, cannot sign in yet."""
    if provider.account_host is None:
        return None
    named = (config.get("settings") or {}).get(provider.account_host.setting)
    try:
        return provider.server(named if isinstance(named, str) else "")
    except ValueError:
        raise ProblemError(
            409,
            slug="oauth-account-needed",
            detail=f"Name the {provider.title} account in the source's settings before signing in.",
        ) from None


# ---------------------------------------------------------------------------------------------- callback
async def _refused(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, provider: str, reason: str
) -> None:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.oauth_refused",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details={"provider": provider, "reason": reason},
        )


def _printable(text: str) -> bool:
    return all(0x21 <= ord(c) <= 0x7E for c in text)


async def _claim(state: AppState, ctx: OrgContext, claims: StateClaims) -> OAuthState:
    """The sign-in's row, marked used, in one transaction; refused when it is not this caller's or was used."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        row = (
            await session.execute(
                select(OAuthState).where(OAuthState.id == claims.state_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or (row.org_id, row.user_id, row.source_id, row.provider) != (
            claims.org_id,
            claims.user_id,
            claims.source_id,
            claims.provider,
        ):
            raise _invalid()
        if row.used_at is not None:
            raise ProblemError(
                400, slug="oauth-state-used", detail="This sign-in was finished already. Start it again."
            )
        row.used_at = _now()
        await session.flush()
        session.expunge(row)
        return row


async def callback(
    state: AppState,
    ctx: OrgContext,
    state_text: str,
    code: str | None,
    error: str | None,
    server: str | None = None,
    named: dict[str, str] | None = None,
) -> SourceOut:
    key = state_key(state)
    try:
        claims = read_state(key, state_text)
    except StateError:
        log.warning("an OAuth callback with a state DCS did not sign")
        raise _invalid() from None
    if claims.org_id != ctx.org_id or claims.user_id != ctx.user.id:
        log.warning("an OAuth callback with another session's state")
        raise _invalid()
    provider = _provider(state, claims.provider)
    if claims.expires < int(_now().timestamp()):
        await _refused(state, ctx, claims.source_id, provider.id, "state_expired")
        raise ProblemError(
            400,
            slug="oauth-state-expired",
            detail="The sign-in took longer than ten minutes. Start it again.",
            source_id=str(claims.source_id),
        )
    try:
        row = await _claim(state, ctx, claims)
    except ProblemError as exc:
        if exc.slug == "oauth-state-used":
            exc.extensions["source_id"] = str(claims.source_id)
        raise
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _read_source(session, ctx, claims.source_id)  # deleted meanwhile: 404
    if error is not None:
        reason = error if error in VENDOR_ERRORS else "other"
        await _refused(state, ctx, claims.source_id, provider.id, f"vendor_{reason}")
        raise ProblemError(
            400,
            slug="oauth-denied",
            detail=f"The sign-in at {provider.title} was not completed.",
            reason=reason,
            source_id=str(claims.source_id),
        )
    if not code or len(code) > MAX_CODE or not _printable(code):
        await _refused(state, ctx, claims.source_id, provider.id, "code_invalid")
        raise ProblemError(
            400,
            slug="oauth-code-invalid",
            detail="The app sent no usable sign-in code.",
            source_id=str(claims.source_id),
        )
    try:  # a regional provider's callback names the account's server: one of the provider's (ADR-0130)
        chosen = provider.server(server)
        if provider.account_host is not None and chosen != _account_server(provider, source.config):
            raise ValueError(
                "the callback names another account than the source's"
            )  # Shopify's shop (ADR-0136)
    except (ValueError, ProblemError):
        await _refused(state, ctx, claims.source_id, provider.id, "server_invalid")
        raise ProblemError(
            400,
            slug="oauth-code-invalid",
            detail=f"The sign-in named a {provider.title} server DCS does not know.",
            source_id=str(claims.source_id),
        ) from None
    kept = {
        name: (named or {}).get(name, "") for name in provider.from_callback
    }  # QuickBooks' realmId (ADR-0133)
    if not all(provider.keep[name].fits(value) for name, value in kept.items()):
        await _refused(state, ctx, claims.source_id, provider.id, "callback_invalid")
        raise ProblemError(
            400,
            slug="oauth-code-invalid",
            detail=f"{provider.title} sent the sign-in back without the account it was for.",
            source_id=str(claims.source_id),
        )

    recipient = transit_recipient(state.settings)
    box = seal_to(recipient, code.encode(), build_aad(ctx.tenant_id, OAUTH_CODE_KIND, str(claims.source_id)))
    inp = ExchangeCodeInput(
        str(ctx.org_id),
        ctx.tenant_id,
        str(claims.source_id),
        provider.id,
        str(claims.state_id),
        box.to_text(),
        row.verifier_box or "",
        row.redirect_uri,
        chosen or "",
        kept,
    )
    try:
        result = await state.workflows.execute(
            EXCHANGE_CODE_WORKFLOW,
            inp,
            workflow_id=workflow_id("oauth", ctx.tenant_id, f"{claims.source_id}.{claims.state_id.hex[:12]}"),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=ExchangeCodeResult,
            execution_timeout=EXCHANGE_WAIT,
        )
    except WorkflowUnavailableError:
        result = ExchangeCodeResult(False, "unavailable")
    if not result.stored:
        reason = result.reason or "vendor_error"
        await _refused(state, ctx, claims.source_id, provider.id, reason)
        raise ProblemError(
            409,
            slug="oauth-not-completed",
            detail=f"DCS could not finish signing in to {provider.title}. Start the sign-in again.",
            reason=reason,
            source_id=str(claims.source_id),
        )
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, claims.source_id, lock=True)
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.credential_stored",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source.id),
            details={"kind": OAUTH_TOKEN_KIND, "provider": provider.id, "rotated": result.rotated},
        )
        if source.status in MENDABLE:
            source.status = "active"
            source.updated_at = _now()
            await session.flush()
            await audit.emit(
                session,
                actor=ctx.actor,
                action="source.updated",
                org_id=ctx.org_id,
                target_type="source",
                target_id=str(source.id),
                details={"status": "active"},
            )
        out = (
            await _summaries(
                session,
                ctx.org_id,
                [source],
                await source_schedules.policy_of(state.config),
                hook_base=state.settings.webhook_base_url,
            )
        )[0]
    await reauth.keep(state.workflows, ctx.org_id, ctx.tenant_id, claims.source_id)  # after the commit
    return out
