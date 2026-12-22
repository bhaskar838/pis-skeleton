"""``acquire.exchange_code`` (P4-T5b, ADR-0122) on a real Control DB, as ``dcs_control_acquire``, behind control-api's
OAuth start and callback: the code and the verifier are opened only for the source and sign-in they were sealed for,
exchanged at the provider's token endpoint with the panel's app (its secret read by this login alone), and the tokens
sealed with the tenant's key as the source's ``oauth_token`` credential; a regional account at its own server, with its
API address kept (ADR-0130). The vendor's refusals come back as reason
codes; no log line holds a code, a verifier, the app's secret or a token. The token endpoint is a stand-in adapter;
``test_a_private_token_host_is_blocked`` goes through the real egress guard."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from pydantic import SecretStr
from requests.adapters import BaseAdapter
from sqlalchemy import select
from temporalio.exceptions import ApplicationError

from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import SYNC_REFUSED
from acquire_worker.credentials import transit_key
from acquire_worker.egress import EgressPolicy
from acquire_worker.oauth import OAUTH_SECRETS, OAuthActivities, reason_for
from acquire_worker.worker import record_versions
from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.config.catalog import oauth_client_id_key, oauth_client_secret_key
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import Credential, Source, TenantKey
from control_api.state import WorkflowUnavailableError
from control_api.testing import TRANSIT_PUBLIC
from dcs_connector_sdk.oauth import AccountHost, Kept, Provider, Regional
from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_contracts.workflows import (
    EXCHANGE_CODE_WORKFLOW,
    OAUTH_CODE_KIND,
    OAUTH_VERIFIER_KIND,
    ExchangeCodeInput,
    ExchangeCodeResult,
)
from dcs_vault import Sealed, Vault, build_aad
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault.transit import load_public, seal_to

pytestmark = pytest.mark.integration

CLIENT_ID = "dcs-hubspot-app"
CLIENT_SECRET = "app-secret-NeverLogged-4711"
CODE = "hc_SignInCode-0123456789abcdef"
ACCESS = "at_AccessToken-0123456789"
REFRESH = "rt_RefreshToken-9876543210"
TOKEN_URL = "https://api.hubapi.com/oauth/2026-03/token"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "pipedesk",
    "version": "1.0.0",
    "auth": [{"type": "oauth2", "provider": "hubspot"}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {
            "name": "contacts",
            "title": "Contacts",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        }
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


class Pipedesk(RestConnector):
    id = "pipedesk"
    version = "1.0.0"
    BASE_URL = "https://api.pipedesk.test"
    SPEC_DOC = SPEC
    START_SETTING = None
    CHECK = ("/v1/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "contacts": RestStream("/v1/contacts", "data", "single_page")
    }


class _Answer(BaseAdapter):
    def __init__(self, endpoint: TokenEndpoint) -> None:
        super().__init__()
        self.endpoint = endpoint

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        self.endpoint.requests.append(request)
        if self.endpoint.error is not None:
            raise self.endpoint.error
        response = requests.Response()
        response.status_code = self.endpoint.status
        response._content = json.dumps(self.endpoint.answer).encode()
        response.headers["Content-Type"] = "application/json"
        response.encoding = "utf-8"
        response.url = request.url or ""
        response.request = request
        return response

    def close(self) -> None:
        pass


@dataclass
class TokenEndpoint:
    """The provider's token endpoint, as the adapter factory the worker mounts: what it was sent, and the policy."""

    answer: dict[str, Any] = field(
        default_factory=lambda: {
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "expires_in": 1800,
            "token_type": "bearer",
        }
    )
    status: int = 200
    error: Exception | None = None
    requests: list[requests.PreparedRequest] = field(default_factory=list)
    policies: list[EgressPolicy] = field(default_factory=list)

    def __call__(self, policy: EgressPolicy) -> BaseAdapter:
        self.policies.append(policy)
        return _Answer(self)

    def body(self) -> dict[str, str]:
        [request] = self.requests
        raw = request.body.decode() if isinstance(request.body, bytes) else str(request.body)
        return {k: v[0] for k, v in parse_qs(raw).items()}


@pytest.fixture(params=[True, False], ids=["pkce", "no-pkce"])
def provider(control: Any, request: pytest.FixtureRequest) -> Iterator[Provider]:
    """HubSpot's provider, with and without PKCE, on both sides."""
    real = control.state.oauth_providers["hubspot"]
    test = dataclasses.replace(real, pkce=request.param)
    control.state.oauth_providers["hubspot"] = test
    yield test
    control.state.oauth_providers["hubspot"] = real


@pytest.fixture
async def app(control: Any) -> AsyncIterator[None]:
    actor = Actor.system("test")
    await control.state.config.set(oauth_client_id_key("hubspot"), CLIENT_ID, actor=actor)
    await control.state.config.set_secret(oauth_client_secret_key("hubspot"), CLIENT_SECRET, actor=actor)
    yield
    await control.state.config.reset(oauth_client_id_key("hubspot"), actor=actor)
    await control.state.config.clear_secret(oauth_client_secret_key("hubspot"), actor=actor)


@pytest.fixture
async def worker(
    control: Any, cluster: Any, provider: Provider, app: None
) -> AsyncIterator[tuple[OAuthActivities, TokenEndpoint]]:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    registry = ConnectorRegistry({"pipedesk": Pipedesk})
    await record_versions(db, registry)  # control-api reads the spec there
    vault = Vault(build_key_service(settings))
    config = ConfigRegistry(
        db, settings, lambda: vault, values_only=True, secret_prefix=OAUTH_SECRETS, ttl_s=0
    )
    endpoint = TokenEndpoint()
    acts = OAuthActivities(
        settings, db, vault, config, registry, transit_key(settings), {"hubspot": provider}, endpoint
    )

    async def run(inp: ExchangeCodeInput) -> ExchangeCodeResult:  # as ExchangeCodeWorkflow answers
        try:
            return await acts.exchange_code(inp)
        except ApplicationError as exc:
            raise WorkflowUnavailableError(EXCHANGE_CODE_WORKFLOW) from exc

    control.state.workflows.handlers[EXCHANGE_CODE_WORKFLOW] = run
    yield acts, endpoint
    control.state.workflows.handlers.pop(EXCHANGE_CODE_WORKFLOW, None)
    await db.dispose()


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Pipedesk Partners", "IN")
    return {"org": o, "id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


async def oauth_source(control: Any, org: dict[str, Any]) -> str:
    r = await control.client.post(
        "/v1/sources",
        json={
            "channel": "api",
            "connector": "pipedesk",
            "name": f"Pipedesk {uuid.uuid4().hex[:6]}",
            "auth_type": "oauth2",
            "settings": {},
            "streams": [],
        },
        headers=org["headers"],
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def sign_in(
    control: Any,
    org: dict[str, Any],
    source_id: str,
    code: str = CODE,
    server: str | None = None,
    realm: str | None = None,
) -> Any:
    r = await control.client.get(
        "/v1/oauth/hubspot/start", params={"source_id": source_id}, headers=org["headers"]
    )
    assert r.status_code == 200, r.text
    state = parse_qs(urlsplit(r.json()["authorize_url"]).query)["state"][0]
    params = {"state": state, "code": code} | ({"server": server} if server is not None else {})
    params |= {"realmId": realm} if realm is not None else {}
    return await control.client.get("/v1/oauth/callback", params=params, headers=org["headers"])


def service_logs(caplog: pytest.LogCaptureFixture) -> str:
    """What the services logged. The test client's own request lines (``httpx``) are left out: they print the URL the
    test sent, and the services keep that logger and uvicorn's access log at WARNING (``configure_logging``)."""
    return " ".join(
        f"{rec.getMessage()} {rec.__dict__}"
        for rec in caplog.records
        if not rec.name.startswith(("httpx", "httpcore"))
    )


async def tokens_of(
    control: Any, org: dict[str, Any], source_id: str
) -> tuple[dict[str, str], Credential] | None:
    """The source's tokens as the sync will open them."""
    async with control.state.db.platform_tx() as s:
        cred = await s.scalar(
            select(Credential).where(
                Credential.source_id == uuid.UUID(source_id), Credential.kind == "oauth_token"
            )
        )
        key = await s.get(TenantKey, uuid.UUID(org["id"]))
    if cred is None:
        return None
    assert key is not None
    tkey = VaultTenantKey(org["tenant"], key.kms_key_arn, bytes(key.wrapped_dek))
    plain = await Vault(build_key_service(control.settings)).open(
        tkey, Sealed(bytes(cred.ciphertext), bytes(cred.nonce), cred.aad)
    )
    return json.loads(plain), cred


async def test_the_code_is_exchanged_and_the_tokens_sealed_for_the_source(
    control: Any,
    org: dict[str, Any],
    worker: tuple[OAuthActivities, TokenEndpoint],
    provider: Provider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _, endpoint = worker
    source_id = await oauth_source(control, org)
    before = datetime.now(UTC)
    r = await sign_in(control, org, source_id)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active" and r.json()["api"]["credential"] is True

    # One POST to the token endpoint, which is all the session could reach, with the app in the form.
    [request] = endpoint.requests
    assert request.method == "POST" and request.url == TOKEN_URL
    [policy] = endpoint.policies
    assert policy.hosts == frozenset({"api.hubapi.com"}) and policy.private_ok == frozenset()
    body = endpoint.body()
    assert body["grant_type"] == "authorization_code" and body["code"] == CODE
    assert body["redirect_uri"] == "http://web.test/oauth/callback"
    assert (body["client_id"], body["client_secret"]) == (CLIENT_ID, CLIENT_SECRET)
    assert ("code_verifier" in body) is provider.pkce
    assert "Proxy-Authorization" not in request.headers

    held = await tokens_of(control, org, source_id)
    assert held is not None
    fields, cred = held
    assert fields["access_token"] == ACCESS and fields["refresh_token"] == REFRESH
    assert fields["token_type"] == "bearer"
    assert cred.aad == build_aad(org["tenant"], "oauth_token", source_id)
    assert ACCESS.encode() not in cred.ciphertext and REFRESH.encode() not in cred.ciphertext
    assert cred.expires_at is not None
    assert before + timedelta(seconds=1790) <= cred.expires_at <= datetime.now(UTC) + timedelta(seconds=1800)
    assert datetime.fromisoformat(fields["expires_at"]) == cred.expires_at

    # A second sign-in replaces them in place.
    endpoint.requests.clear()
    endpoint.answer = endpoint.answer | {"access_token": "at_second", "refresh_token": "rt_second"}
    assert (await sign_in(control, org, source_id)).status_code == 200
    again = await tokens_of(control, org, source_id)
    assert again is not None and again[0]["access_token"] == "at_second"
    assert again[1].id == cred.id and again[1].rotated_at is not None

    secrets = (
        CODE,
        CLIENT_SECRET,
        ACCESS,
        REFRESH,
        "at_second",
        "rt_second",
        body.get("code_verifier", CODE),
    )
    logged = service_logs(caplog)
    assert [s for s in secrets if s in logged] == []


@pytest.mark.parametrize(
    ("status", "answer", "reason"),
    [
        (400, {"error": "invalid_grant", "error_description": f"code {CODE} expired"}, "code_refused"),
        (401, {"error": "invalid_client"}, "app_refused"),
        (400, {"error": "unauthorized_client"}, "app_refused"),
        (400, {"error": "slow_down"}, "vendor_error"),
        (200, {"access_token": ACCESS, "token_type": "mac"}, "vendor_error"),  # not a bearer token
        (200, {"token_type": "bearer"}, "vendor_error"),  # no token at all
    ],
)
async def test_the_vendors_refusal_comes_back_as_a_reason(
    control: Any,
    org: dict[str, Any],
    worker: tuple[OAuthActivities, TokenEndpoint],
    status: int,
    answer: dict[str, Any],
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _, endpoint = worker
    endpoint.status, endpoint.answer = status, answer
    source_id = await oauth_source(control, org)
    r = await sign_in(control, org, source_id)
    assert r.status_code == 409 and r.json()["reason"] == reason, r.text
    assert CODE not in r.text and await tokens_of(control, org, source_id) is None
    assert CODE not in service_logs(caplog) and ACCESS not in service_logs(caplog)


async def test_a_vendor_out_of_reach_is_unreachable(
    control: Any, org: dict[str, Any], worker: tuple[OAuthActivities, TokenEndpoint]
) -> None:
    _, endpoint = worker
    endpoint.error = requests.ConnectTimeout("timed out")
    source_id = await oauth_source(control, org)
    r = await sign_in(control, org, source_id)
    assert r.status_code == 409 and r.json()["reason"] == "unreachable"


async def test_without_the_apps_secret_nothing_is_sent(
    control: Any, org: dict[str, Any], worker: tuple[OAuthActivities, TokenEndpoint]
) -> None:
    _, endpoint = worker
    await control.state.config.clear_secret(oauth_client_secret_key("hubspot"), actor=Actor.system("test"))
    source_id = await oauth_source(control, org)
    r = await sign_in(control, org, source_id)
    assert r.status_code == 409 and r.json()["reason"] == "app_missing"
    assert endpoint.requests == []


async def test_a_private_token_host_is_blocked(
    control: Any, org: dict[str, Any], worker: tuple[OAuthActivities, TokenEndpoint], provider: Provider
) -> None:
    from acquire_worker.egress import GuardedAdapter

    acts, endpoint = worker
    acts.providers = {"hubspot": dataclasses.replace(provider, token_url="https://127.0.0.1/oauth/token")}
    acts.adapters = GuardedAdapter  # the real guard: nothing leaves for a private address
    source_id = await oauth_source(control, org)
    r = await sign_in(control, org, source_id)
    assert r.status_code == 409 and r.json()["reason"] == "blocked_address"
    assert endpoint.requests == []


# -------------------------------------------------------------------------------- boxes not for this worker
def box(tenant: str, kind: str, purpose: str, text: str = CODE) -> str:
    return seal_to(load_public(TRANSIT_PUBLIC), text.encode(), build_aad(tenant, kind, purpose)).to_text()


async def test_boxes_sealed_for_another_purpose_never_open(
    control: Any, org: dict[str, Any], worker: tuple[OAuthActivities, TokenEndpoint], provider: Provider
) -> None:
    acts, endpoint = worker
    source_id = await oauth_source(control, org)
    tenant = org["tenant"]

    def inp(**over: str) -> ExchangeCodeInput:
        values = {
            "org_id": org["id"],
            "tenant_id": tenant,
            "source_id": source_id,
            "provider": "hubspot",
            "state_id": str(uuid.uuid4()),
            "code_box": box(tenant, OAUTH_CODE_KIND, source_id),
            "verifier_box": box(tenant, OAUTH_VERIFIER_KIND, "elsewhere", "v" * 64) if provider.pkce else "",
            "redirect_uri": "http://web.test/oauth/callback",
        }
        return ExchangeCodeInput(**(values | over))

    refusals = [
        inp(code_box=box(tenant, OAUTH_CODE_KIND, str(uuid.uuid4()))),  # another source's code
        inp(code_box=box("t_someone_else", OAUTH_CODE_KIND, source_id)),  # another tenant's
        inp(code_box=box(tenant, "source_auth", source_id)),  # another kind
        inp(provider="nobody"),
        inp(org_id=str(uuid.uuid4())),
        inp(source_id=str(uuid.uuid4())),
    ]
    if provider.pkce:
        refusals += [inp(), inp(verifier_box="")]  # a verifier for another sign-in; none at all
    for bad in refusals:
        with pytest.raises(ApplicationError) as caught:
            await acts.exchange_code(bad)
        assert caught.value.type == SYNC_REFUSED and CODE not in str(caught.value)
    assert endpoint.requests == [] and await tokens_of(control, org, source_id) is None


def test_token_errors_become_reasons() -> None:
    assert reason_for("invalid_grant") == "code_refused"
    assert reason_for("invalid_client") == reason_for("unauthorized_client") == "app_refused"
    assert reason_for("server_error") == reason_for(None) == "vendor_error"


async def test_a_regional_account_is_exchanged_at_its_server_and_its_address_kept(
    control: Any,
    org: dict[str, Any],
    worker: tuple[OAuthActivities, TokenEndpoint],
    provider: Provider,
) -> None:
    """ADR-0130: the callback names the account's server, where the code is exchanged; the answer's API address is
    kept with the tokens, with the server every refresh goes to. A server the provider does not list sends nothing."""
    acts, endpoint = worker
    regional = dataclasses.replace(
        provider,
        keep={"api_domain": Kept(re.compile(r"^https://api\.hubapi\.(com|eu)$"), "https://api.hubapi.com")},
        regional=Regional("accounts-server", ("https://api.hubapi.com", "https://api.hubapi.eu")),
    )
    control.state.oauth_providers["hubspot"] = regional
    acts.providers["hubspot"] = regional  # type: ignore[index]  # the worker's own dict
    endpoint.answer = endpoint.answer | {"api_domain": "https://api.hubapi.eu"}
    source_id = await oauth_source(control, org)

    r = await sign_in(control, org, source_id, server="https://api.hubapi.EU/")
    assert r.status_code == 200, r.text
    [request] = endpoint.requests
    assert request.url == "https://api.hubapi.eu/oauth/2026-03/token"
    assert endpoint.policies[-1].hosts == frozenset({"api.hubapi.eu"})
    held = await tokens_of(control, org, source_id)
    assert held is not None
    assert held[0]["api_domain"] == "https://api.hubapi.eu"
    assert held[0]["token_server"] == "https://api.hubapi.eu"

    endpoint.requests.clear()
    refused = await sign_in(control, org, source_id, server="https://evil.test")
    assert refused.status_code == 400 and refused.json()["type"].endswith("/oauth-code-invalid")
    assert endpoint.requests == []

    endpoint.answer = endpoint.answer | {"api_domain": "https://api.evil.test"}  # not an address DCS reaches
    bad = await sign_in(control, org, source_id)
    assert bad.status_code == 409 and bad.json()["reason"] == "vendor_error", bad.text
    again = await tokens_of(control, org, source_id)
    assert again is not None and again[0]["api_domain"] == "https://api.hubapi.eu"  # the earlier tokens stay


async def test_the_company_the_callback_names_is_kept_with_the_tokens(
    control: Any,
    org: dict[str, Any],
    worker: tuple[OAuthActivities, TokenEndpoint],
    provider: Provider,
) -> None:
    """ADR-0133: QuickBooks' realmId comes in the callback, not the token answer; it is kept with the tokens."""
    acts, _ = worker
    realm = Kept(re.compile(r"^[0-9]{1,32}$"), "4620816365175201", "callback")
    kept = dataclasses.replace(provider, keep={"realmId": realm})
    control.state.oauth_providers["hubspot"] = kept
    acts.providers["hubspot"] = kept  # type: ignore[index]  # the worker's own dict
    source_id = await oauth_source(control, org)
    r = await sign_in(control, org, source_id, realm="4620816365175201")
    assert r.status_code == 200, r.text
    held = await tokens_of(control, org, source_id)
    assert held is not None and held[0]["realmId"] == "4620816365175201"


async def test_a_shops_code_is_exchanged_at_the_shop_with_the_providers_token_params(
    control: Any,
    org: dict[str, Any],
    worker: tuple[OAuthActivities, TokenEndpoint],
    provider: Provider,
) -> None:
    """ADR-0136: an account host's code goes to the token endpoint's path at the shop, with the provider's token
    parameters (Shopify's expiring=1), and the shop is kept as the server every refresh goes to."""
    acts, endpoint = worker
    shop = dataclasses.replace(
        provider,
        authorize_url="https://dcs-example.myshopify.com/admin/oauth/authorize",
        token_url="https://dcs-example.myshopify.com/admin/oauth/access_token",
        account_host=AccountHost(
            "shop", "shop", re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$"), "dcs-example.myshopify.com"
        ),
        token_params={"expiring": "1"},
    )
    control.state.oauth_providers["hubspot"] = shop
    acts.providers["hubspot"] = shop  # type: ignore[index]  # the worker's own dict
    source_id = await oauth_source(control, org)
    async with control.state.db.platform_tx() as s:
        row = await s.get(Source, uuid.UUID(source_id))
        assert row is not None
        row.config = {**row.config, "settings": {"shop": "kesari-naturals.myshopify.com"}}

    r = await sign_in(control, org, source_id, server="kesari-naturals.myshopify.com")
    assert r.status_code == 200, r.text
    [request] = endpoint.requests
    assert request.url == "https://kesari-naturals.myshopify.com/admin/oauth/access_token"
    assert endpoint.body()["expiring"] == "1" and endpoint.body()["grant_type"] == "authorization_code"
    assert endpoint.policies[-1].hosts == frozenset({"kesari-naturals.myshopify.com"})
    held = await tokens_of(control, org, source_id)
    assert held is not None and held[0]["token_server"] == "https://kesari-naturals.myshopify.com"


async def test_a_short_lived_token_is_traded_for_a_long_lived_one_before_it_is_kept(
    control: Any,
    org: dict[str, Any],
    worker: tuple[OAuthActivities, TokenEndpoint],
    provider: Provider,
) -> None:
    """ADR-0139: Meta's code buys a short-lived token; the provider's second grant trades it, sent under the grant's
    own name, and the long-lived answer is what DCS keeps. An answer without a token to trade is the vendor's error."""
    acts, endpoint = worker
    meta = dataclasses.replace(
        provider, refresh="none", access_lifetime_s=5184000, exchange_grant="fb_exchange_token"
    )
    control.state.oauth_providers["hubspot"] = meta
    acts.providers["hubspot"] = meta  # type: ignore[index]  # the worker's own dict
    source_id = await oauth_source(control, org)
    endpoint.answer = {"access_token": "EAAcassette-long", "token_type": "bearer", "expires_in": 5183944}

    r = await sign_in(control, org, source_id)
    assert r.status_code == 200, r.text
    code, trade = endpoint.requests
    raw = trade.body.decode() if isinstance(trade.body, bytes) else str(trade.body)
    sent = {k: v[0] for k, v in parse_qs(raw).items()}
    assert sent["grant_type"] == "fb_exchange_token" and sent["fb_exchange_token"] == "EAAcassette-long"
    assert code.url == trade.url
    held = await tokens_of(control, org, source_id)
    assert (
        held is not None and held[0]["access_token"] == "EAAcassette-long" and "refresh_token" not in held[0]
    )

    endpoint.requests.clear()
    endpoint.answer = {"token_type": "bearer"}  # nothing to trade
    bad = await sign_in(control, org, source_id)
    assert bad.status_code == 409 and bad.json()["reason"] == "vendor_error", bad.text
    assert len(endpoint.requests) == 1
