"""The OAuth broker (P4-T5b, ADR-0122) on a real Control DB: an OAuth source connected without fields, the sign-in's
start (the vendor's address, the state's row, the PKCE verifier sealed for the acquire worker) and its callback (the
code sealed and exchanged, the source mended, audited without a code, a state or a token). Tampered, replayed,
expired, borrowed and cross-organisation states are refused, and nothing is exchanged for them. The worker is a
stand-in that opens the boxes with the test transit key: ``acquire_worker/tests/test_oauth.py`` runs its side."""

from __future__ import annotations

import dataclasses
import logging
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from control_api.audit import Actor
from control_api.bootstrap import CONTROL_DB
from control_api.config.catalog import oauth_app_id_key, oauth_client_id_key
from control_api.models import AuditEvent, Credential, OAuthState, Source
from control_api.oauth import StateClaims, read_state, sign_state
from control_api.reauth import token_workflow_id
from control_api.testing import OAUTH_STATE_SECRET, TRANSIT_PRIVATE, seed_connector
from dcs_connector_sdk.oauth import AccountHost, Kept, Provider, Regional, challenge_of
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    EXCHANGE_CODE_WORKFLOW,
    OAUTH_CODE_KIND,
    OAUTH_TOKEN_KIND,
    OAUTH_VERIFIER_KIND,
    STORE_CREDENTIAL_WORKFLOW,
    TOKEN_WORKFLOW,
    ExchangeCodeInput,
    ExchangeCodeResult,
    StoreCredentialInput,
    StoreCredentialResult,
    TokenInput,
)
from dcs_vault import VaultIntegrityError, build_aad
from dcs_vault.transit import TransitBox, load_private, open_box

pytestmark = pytest.mark.integration

KEY = OAUTH_STATE_SECRET.encode()
CLIENT_ID = "dcs-test-client"
CODE = "hc_SignInCode-0123456789abcdef"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "crmly",
    "version": "1.0.0",
    "auth": [
        {"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]},
        {"type": "oauth2", "provider": "hubspot"},
    ],
    "config_schema": {
        "type": "object",
        "properties": {"start_date": {"type": "string", "title": "Read data from", "format": "date"}},
        "additionalProperties": False,
    },
    "streams": [
        {
            "name": "contacts",
            "title": "Contacts",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        },
        {"name": "deals", "title": "Deals", "primary_key": ["id"], "cursor_field": None, "default": False},
        {"name": "notes", "title": "Notes", "primary_key": ["id"], "cursor_field": None, "default": False},
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


@dataclass
class Exchange:
    """Stands in for the acquire worker's ``acquire.exchange_code``: opens both boxes and keeps a token credential,
    or answers ``refusal``."""

    control: Any
    seen: list[tuple[ExchangeCodeInput, str, str | None]] = field(default_factory=list)
    refusal: str | None = None

    async def __call__(self, inp: ExchangeCodeInput) -> ExchangeCodeResult:
        private = load_private(TRANSIT_PRIVATE)
        code_aad = build_aad(inp.tenant_id, OAUTH_CODE_KIND, inp.source_id)
        code = open_box(private, TransitBox.from_text(inp.code_box), code_aad).decode()
        verifier = None
        if inp.verifier_box:
            verifier_aad = build_aad(inp.tenant_id, OAUTH_VERIFIER_KIND, inp.state_id)
            verifier = open_box(private, TransitBox.from_text(inp.verifier_box), verifier_aad).decode()
        self.seen.append((inp, code, verifier))
        if self.refusal is not None:
            return ExchangeCodeResult(False, self.refusal)
        expires = datetime.now(UTC) + timedelta(minutes=30)
        async with self.control.state.db.platform_tx() as s:
            earlier = await s.scalar(
                select(Credential).where(
                    Credential.source_id == uuid.UUID(inp.source_id), Credential.kind == OAUTH_TOKEN_KIND
                )
            )
            if earlier is None:
                s.add(
                    Credential(
                        org_id=uuid.UUID(inp.org_id),
                        source_id=uuid.UUID(inp.source_id),
                        kind=OAUTH_TOKEN_KIND,
                        ciphertext=b"sealed",
                        nonce=b"n" * 12,
                        aad=build_aad(inp.tenant_id, OAUTH_TOKEN_KIND, inp.source_id),
                        expires_at=expires,
                    )
                )
            else:
                earlier.expires_at = expires
        return ExchangeCodeResult(True, rotated=earlier is not None, expires_at=expires.isoformat())


@pytest.fixture
def provider(control: Any) -> Iterator[Provider]:
    """HubSpot's provider with PKCE and the test connector's scopes, so both are exercised."""
    real = control.state.oauth_providers["hubspot"]
    test = dataclasses.replace(
        real,
        pkce=True,
        connector_scopes={
            "crmly": {"contacts": ("crm.objects.contacts.read",), "deals": ("crm.objects.deals.read",)}
        },
    )
    control.state.oauth_providers["hubspot"] = test
    yield test
    control.state.oauth_providers["hubspot"] = real


@pytest.fixture
async def app(control: Any) -> AsyncIterator[None]:
    actor = Actor.system("test")
    await control.state.config.set(oauth_client_id_key("hubspot"), CLIENT_ID, actor=actor)
    yield
    await control.state.config.reset(oauth_client_id_key("hubspot"), actor=actor)


@pytest.fixture
async def exchange(control: Any, cluster: Any, provider: Provider, app: None) -> AsyncIterator[Exchange]:
    await seed_connector(cluster, SPEC)
    x = Exchange(control)
    control.state.workflows.handlers[EXCHANGE_CODE_WORKFLOW] = x
    yield x
    control.state.workflows.handlers.pop(EXCHANGE_CODE_WORKFLOW, None)


async def new_org(control: Any, name: str) -> dict[str, Any]:
    token, o = await control.signup(name, "IN")
    return {"token": token, "org": o, "id": o["id"], "headers": control.auth(token, o["id"])}


@pytest.fixture
async def org(control: Any, exchange: Exchange) -> dict[str, Any]:
    return await new_org(control, "Pipeline Partners")


async def oauth_source(control: Any, org: dict[str, Any], streams: list[str] | None = None) -> dict[str, Any]:
    r = await control.client.post(
        "/v1/sources",
        json={
            "channel": "api",
            "connector": "crmly",
            "name": f"CRM {uuid.uuid4().hex[:6]}",
            "auth_type": "oauth2",
            "settings": {},
            "streams": ["contacts", "deals"] if streams is None else streams,
        },
        headers=org["headers"],
    )
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


async def start(control: Any, org: dict[str, Any], source_id: str, provider: str = "hubspot") -> Any:
    return await control.client.get(
        f"/v1/oauth/{provider}/start", params={"source_id": source_id}, headers=org["headers"]
    )


def query_of(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def signed_in(control: Any, org: dict[str, Any], source_id: str) -> str:
    r = await start(control, org, source_id)
    assert r.status_code == 200, r.text
    return query_of(r.json()["authorize_url"])["state"]


async def finish(control: Any, org: dict[str, Any], state: str, **params: str) -> Any:
    return await control.client.get(
        "/v1/oauth/callback", params={"state": state, "code": CODE} | params, headers=org["headers"]
    )


async def audit_of(control: Any, org_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action.like("source.%"))
            .order_by(AuditEvent.id)
        )
    return [(a, d or {}) for a, d in rows.tuples()]


async def state_row(control: Any, state: str) -> OAuthState | None:
    async with control.state.db.platform_tx() as s:
        row: OAuthState | None = await s.get(OAuthState, read_state(KEY, state).state_id)
        return row


async def member(control: Any, o: dict[str, Any], role: str) -> dict[str, Any]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites", json={"email": email, "role": role}, headers=o["headers"]
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return {"id": o["id"], "headers": control.auth(token, o["id"])}


def service_logs(caplog: pytest.LogCaptureFixture) -> str:
    """What the services logged. The test client's own request lines (``httpx``) are left out: they print the URL the
    test sent, and the services keep that logger and uvicorn's access log at WARNING (``configure_logging``)."""
    return " ".join(
        f"{rec.getMessage()} {rec.__dict__}"
        for rec in caplog.records
        if not rec.name.startswith(("httpx", "httpcore"))
    )


def slug(r: Any) -> str:
    return str(r.json()["type"]).rsplit("/", 1)[-1]


def kept(control: Any, source_id: str) -> list[tuple[str, Any, str, Any]]:
    """The source's ``TokenWorkflow`` signals (ADR-0123): what a finished sign-in asks for."""
    return [s for s in control.state.workflows.signalled if s[0] == TOKEN_WORKFLOW and source_id in s[2]]


# ---------------------------------------------------------------------------------------------- connecting
async def test_an_oauth_source_is_connected_without_fields_and_waits_for_its_sign_in(
    control: Any, org: dict[str, Any]
) -> None:
    out = await oauth_source(control, org)
    assert out["status"] == "needs_reauth" and out["api"]["auth_type"] == "oauth2"
    assert out["api"]["credential"] is False
    assert [a for a, _ in await audit_of(control, org["id"])] == ["source.created"]
    r = await control.client.post(f"/v1/sources/{out['id']}/sync", json={}, headers=org["headers"])
    assert r.status_code == 409 and slug(r) == "source-needs-reauth"


# --------------------------------------------------------------------------------------------------- start
async def test_start_gives_the_vendors_address_and_keeps_the_verifier_sealed(
    control: Any, org: dict[str, Any], provider: Provider
) -> None:
    source = await oauth_source(control, org)
    r = await start(control, org, source["id"])
    assert r.status_code == 200, r.text
    out = r.json()
    url = out["authorize_url"]
    assert url.startswith("https://app.hubspot.com/oauth/authorize?")
    q = query_of(url)
    assert q["client_id"] == CLIENT_ID and q["response_type"] == "code"
    assert q["redirect_uri"] == "http://web.test/oauth/callback"
    assert q["scope"] == "crm.objects.contacts.read crm.objects.deals.read oauth"  # base and chosen streams'
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    expires = datetime.fromisoformat(out["expires_at"])
    assert timedelta(minutes=9) < expires - datetime.now(UTC) <= timedelta(minutes=10)

    claims = read_state(KEY, q["state"])
    assert (str(claims.org_id), str(claims.source_id), claims.provider) == (
        org["id"],
        source["id"],
        "hubspot",
    )
    row = await state_row(control, q["state"])
    assert row is not None and row.used_at is None and row.redirect_uri == q["redirect_uri"]
    assert row.verifier_box and row.user_id == claims.user_id
    # The verifier is sealed for this tenant and sign-in: its challenge is the one sent; it opens for no other.
    tenant = org["org"]["tenant_id"]
    private = load_private(TRANSIT_PRIVATE)
    box = TransitBox.from_text(row.verifier_box)
    verifier = open_box(private, box, build_aad(tenant, OAUTH_VERIFIER_KIND, str(claims.state_id))).decode()
    assert challenge_of(verifier) == q["code_challenge"] and verifier not in url
    with pytest.raises(VaultIntegrityError):
        open_box(private, box, build_aad(tenant, OAUTH_VERIFIER_KIND, str(uuid.uuid4())))
    assert ("source.oauth_started", {"provider": "hubspot", "scopes": 3}) in await audit_of(
        control, org["id"]
    )


async def test_without_pkce_no_verifier_is_kept_and_the_default_streams_scope_it(
    control: Any, org: dict[str, Any], provider: Provider
) -> None:
    control.state.oauth_providers["hubspot"] = dataclasses.replace(provider, pkce=False)
    source = await oauth_source(control, org, streams=[])  # the connector's default streams
    r = await start(control, org, source["id"])
    assert r.status_code == 200, r.text
    q = query_of(r.json()["authorize_url"])
    assert "code_challenge" not in q and q["scope"] == "crm.objects.contacts.read oauth"
    row = await state_row(control, q["state"])
    assert row is not None and row.verifier_box is None


async def test_start_refuses_what_it_cannot_sign_in(
    control: Any, org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await oauth_source(control, org)
    assert (await start(control, org, source["id"], provider="nobody")).status_code == 404
    assert (await start(control, org, source["id"], provider="Bad!")).status_code == 422
    assert (await start(control, org, str(uuid.uuid4()))).status_code == 404

    async def stored(_: StoreCredentialInput) -> StoreCredentialResult:
        return StoreCredentialResult(True, fields=1)

    control.state.workflows.handlers[STORE_CREDENTIAL_WORKFLOW] = stored
    try:
        keyed = await control.client.post(
            "/v1/sources",
            json={
                "channel": "api",
                "connector": "crmly",
                "name": "Keyed",
                "auth_type": "api_key",
                "settings": {},
                "streams": [],
                "credentials": {"api_key": "k"},
            },
            headers=org["headers"],
        )
    finally:
        control.state.workflows.handlers.pop(STORE_CREDENTIAL_WORKFLOW, None)
    assert keyed.status_code == 201, keyed.text
    # A key source signs in with its key, never at the vendor.
    r = await start(control, org, keyed.json()["id"])
    assert r.status_code == 409 and slug(r) == "not-an-oauth-source"

    viewer = await member(control, org, "viewer")
    assert (await start(control, viewer, source["id"])).status_code == 403

    await control.state.config.reset(oauth_client_id_key("hubspot"), actor=Actor.system("test"))
    r = await start(control, org, source["id"])
    assert r.status_code == 503 and slug(r) == "oauth-app-missing"
    await control.state.config.set(oauth_client_id_key("hubspot"), CLIENT_ID, actor=Actor.system("test"))

    monkeypatch.setattr(
        control.state, "settings", control.settings.model_copy(update={"oauth_state_secret": SecretStr("")})
    )
    r = await start(control, org, source["id"])
    assert r.status_code == 503 and slug(r) == "oauth-unavailable"
    async with control.state.db.platform_tx() as s:
        rows = (await s.execute(select(OAuthState).where(OAuthState.org_id == uuid.UUID(org["id"])))).all()
    assert rows == []  # no refused start left a sign-in behind


# ------------------------------------------------------------------------------------------------ callback
async def test_the_callback_exchanges_the_code_sealed_and_mends_the_source(
    control: Any, org: dict[str, Any], exchange: Exchange, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    r = await finish(control, org, state)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["id"] == source["id"] and out["status"] == "active" and out["api"]["credential"] is True
    assert CODE not in r.text and state not in r.text

    # The worker got the code and the verifier, each sealed for this tenant; the code's box opens for no other source.
    [(inp, code, verifier)] = exchange.seen
    tenant = org["org"]["tenant_id"]
    claims = read_state(KEY, state)
    assert (inp.org_id, inp.tenant_id, inp.source_id, inp.provider, inp.state_id) == (
        org["id"],
        tenant,
        source["id"],
        "hubspot",
        str(claims.state_id),
    )
    assert code == CODE and CODE not in inp.code_box and verifier and verifier not in inp.verifier_box
    assert inp.redirect_uri == "http://web.test/oauth/callback"
    with pytest.raises(VaultIntegrityError):
        open_box(
            load_private(TRANSIT_PRIVATE),
            TransitBox.from_text(inp.code_box),
            build_aad(tenant, OAUTH_CODE_KIND, str(uuid.uuid4())),
        )
    [(_, _, wf_id, queue)] = [
        s for s in control.state.workflows.started if s[0] == EXCHANGE_CODE_WORKFLOW and source["id"] in s[2]
    ]
    assert queue == ACQUIRE_TASK_QUEUE and wf_id.startswith(f"wf:oauth:{tenant}:{source['id']}.")

    row = await state_row(control, state)
    assert row is not None and row.used_at is not None
    # The source's TokenWorkflow keeps the new tokens from now on (ADR-0123).
    assert kept(control, source["id"]) == [
        (
            TOKEN_WORKFLOW,
            TokenInput(org["id"], tenant, source["id"]),
            token_workflow_id(tenant, source["id"]),
            "signed_in",
        )
    ]
    events = await audit_of(control, org["id"])
    assert events[-2:] == [
        ("source.credential_stored", {"kind": "oauth_token", "provider": "hubspot", "rotated": False}),
        ("source.updated", {"status": "active"}),
    ]

    # A second sign-in replaces the tokens; the source was active already.
    again = await finish(control, org, await signed_in(control, org, source["id"]))
    assert again.status_code == 200, again.text
    assert (await audit_of(control, org["id"]))[-1] == (
        "source.credential_stored",
        {"kind": "oauth_token", "provider": "hubspot", "rotated": True},
    )
    for text in (service_logs(caplog), str(events)):
        assert CODE not in text and state not in text and verifier not in text


async def test_a_state_is_used_once(control: Any, org: dict[str, Any], exchange: Exchange) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    assert (await finish(control, org, state)).status_code == 200
    replay = await finish(control, org, state, code="hc_another-code")
    assert replay.status_code == 400 and slug(replay) == "oauth-state-used"
    assert replay.json()["source_id"] == source["id"]  # the web app goes back to the source
    assert len(exchange.seen) == 1


async def test_tampered_and_foreign_states_are_invalid(
    control: Any, org: dict[str, Any], exchange: Exchange
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    version, payload, mac = state.split(".")
    claims = read_state(KEY, state)
    other_source = dataclasses.replace(claims, source_id=uuid.uuid4())
    for forged in (
        f"{version}.{payload[:-2]}{'A' if payload[-2] != 'A' else 'B'}{payload[-1]}.{mac}",  # a changed claim
        f"{version}.{payload}.{mac[::-1]}",  # another signature
        f"v2.{payload}.{mac}",  # another version
        sign_state(b"another-deployments-key-0123456789", claims),  # another deployment's key
        sign_state(KEY, other_source),  # signed, but no sign-in of this source has this ID
        sign_state(KEY, dataclasses.replace(claims, state_id=uuid.uuid4())),  # a sign-in DCS never started
        "not-a-state",
        "v1." + "A" * 900 + ".x",
    ):
        r = await finish(control, org, forged)
        assert r.status_code == 400 and slug(r) == "oauth-state-invalid", (forged[:40], r.text)
        assert "source_id" not in r.json()  # a state not known to be the caller's names nothing
    assert (await finish(control, org, "x" * 1025)).status_code == 422
    assert exchange.seen == []
    row = await state_row(control, state)
    assert row is not None and row.used_at is None  # the real one is still the owner's to finish
    assert (await finish(control, org, state)).status_code == 200


async def test_another_organisation_or_person_cannot_finish_a_sign_in(
    control: Any, org: dict[str, Any], exchange: Exchange
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    other_org = await new_org(control, "Borrowed State Ltd")
    colleague = await member(control, org, "data_manager")
    for intruder in (other_org, colleague):
        r = await finish(control, intruder, state)
        assert r.status_code == 400 and slug(r) == "oauth-state-invalid", r.text
        assert source["id"] not in r.text
    # Another organisation's header on the owner's token is no membership at all.
    r = await control.client.get(
        "/v1/oauth/callback",
        params={"state": state, "code": CODE},
        headers=control.auth(org["token"], other_org["id"]),
    )
    assert r.status_code == 404
    # Nor may anyone else start a sign-in for the source.
    assert (await start(control, other_org, source["id"])).status_code == 404
    assert exchange.seen == []
    row = await state_row(control, state)
    assert row is not None and row.used_at is None
    assert (await finish(control, org, state)).status_code == 200


async def test_an_expired_state_is_refused_before_it_is_used(
    control: Any, cluster: Any, org: dict[str, Any], exchange: Exchange
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    claims = read_state(KEY, state)
    stale = sign_state(KEY, dataclasses.replace(claims, expires=int(datetime.now(UTC).timestamp()) - 1))
    r = await finish(control, org, stale)
    assert r.status_code == 400 and slug(r) == "oauth-state-expired" and r.json()["source_id"] == source["id"]
    assert exchange.seen == []
    assert ("source.oauth_refused", {"provider": "hubspot", "reason": "state_expired"}) in await audit_of(
        control, org["id"]
    )
    # Starting again deletes the organisation's expired sign-ins (backdated as the cluster's admin: control-api may
    # change a state's ``used_at`` only).
    admin = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{CONTROL_DB}")
    try:
        await admin.execute(
            "UPDATE oauth_state SET expires_at = now() - interval '1 second' WHERE id = $1", claims.state_id
        )
    finally:
        await admin.close()
    await signed_in(control, org, source["id"])
    assert await state_row(control, state) is None


@pytest.mark.parametrize(("error", "reason"), [("access_denied", "access_denied"), ("<b>pwned</b>", "other")])
async def test_the_vendors_refusal_uses_the_state_and_repeats_only_oauths_code(
    control: Any, org: dict[str, Any], exchange: Exchange, error: str, reason: str
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    r = await control.client.get(
        "/v1/oauth/callback", params={"state": state, "error": error}, headers=org["headers"]
    )
    assert r.status_code == 400 and slug(r) == "oauth-denied" and r.json()["reason"] == reason
    assert r.json()["source_id"] == source["id"]
    assert "pwned" not in r.text and exchange.seen == []
    assert ("source.oauth_refused", {"provider": "hubspot", "reason": f"vendor_{reason}"}) in await audit_of(
        control, org["id"]
    )
    assert slug(await finish(control, org, state)) == "oauth-state-used"


@pytest.mark.parametrize("code", [None, "", "has space", "x" * 2048 + "y", "nul\x00"])
async def test_an_unusable_code_is_refused(
    control: Any, org: dict[str, Any], exchange: Exchange, code: str | None
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    params = {"state": state} | ({} if code is None else {"code": code})
    r = await control.client.get("/v1/oauth/callback", params=params, headers=org["headers"])
    assert r.status_code in (400, 422), r.text
    if r.status_code == 400:
        assert slug(r) == "oauth-code-invalid" and r.json()["source_id"] == source["id"]
    assert exchange.seen == []


@pytest.mark.parametrize("refusal", ["code_refused", "app_refused", "unreachable"])
async def test_an_exchange_that_fails_leaves_the_source_waiting(
    control: Any, org: dict[str, Any], exchange: Exchange, refusal: str
) -> None:
    exchange.refusal = refusal
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    r = await finish(control, org, state)
    assert r.status_code == 409 and slug(r) == "oauth-not-completed" and r.json()["reason"] == refusal
    assert r.json()["source_id"] == source["id"]
    async with control.state.db.platform_tx() as s:
        src = await s.get(Source, uuid.UUID(source["id"]))
        tokens = await s.scalar(select(Credential.id).where(Credential.source_id == uuid.UUID(source["id"])))
    assert src is not None and src.status == "needs_reauth" and tokens is None
    assert ("source.oauth_refused", {"provider": "hubspot", "reason": refusal}) in await audit_of(
        control, org["id"]
    )
    assert kept(control, source["id"]) == []  # no tokens: nothing to keep
    assert slug(await finish(control, org, state)) == "oauth-state-used"  # a new sign-in starts again


async def test_a_worker_out_of_reach_is_not_completed(
    control: Any, org: dict[str, Any], exchange: Exchange
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    control.state.workflows.handlers.pop(EXCHANGE_CODE_WORKFLOW)
    r = await finish(control, org, state)
    assert r.status_code == 409 and r.json()["reason"] == "unavailable"


async def test_a_deleted_source_cannot_finish_its_sign_in(
    control: Any, org: dict[str, Any], exchange: Exchange
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    async with control.state.db.platform_tx() as s:
        src = await s.get(Source, uuid.UUID(source["id"]))
        assert src is not None
        src.status = "deleted"
    r = await finish(control, org, state)
    assert r.status_code == 404 and exchange.seen == []


async def test_a_viewer_cannot_finish_a_sign_in(
    control: Any, org: dict[str, Any], exchange: Exchange
) -> None:
    source = await oauth_source(control, org)
    state = await signed_in(control, org, source["id"])
    viewer = await member(control, org, "viewer")
    assert (await finish(control, viewer, state)).status_code == 403
    assert exchange.seen == []


def test_state_claims_round_trip() -> None:
    claims = StateClaims(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "hubspot", 1_900_000_000)
    assert read_state(KEY, sign_state(KEY, claims)) == claims


async def test_a_regional_callback_passes_its_server_and_an_unknown_one_is_refused(
    control: Any, org: dict[str, Any], exchange: Exchange, provider: Provider
) -> None:
    """ADR-0130: a regional provider's callback names the account's server; control-api passes one of the provider's
    on, normalised, and refuses any other before the code reaches the acquire worker."""
    servers = ("https://api.hubapi.com", "https://api.hubapi.eu")
    control.state.oauth_providers["hubspot"] = dataclasses.replace(
        provider, regional=Regional("accounts-server", servers)
    )
    source = await oauth_source(control, org)
    r = await finish(
        control, org, await signed_in(control, org, source["id"]), server="https://API.hubapi.eu/"
    )
    assert r.status_code == 200, r.text
    assert exchange.seen[-1][0].server == "https://api.hubapi.eu"
    r = await finish(control, org, await signed_in(control, org, source["id"]))
    assert r.status_code == 200 and exchange.seen[-1][0].server == ""
    count = len(exchange.seen)
    r = await finish(control, org, await signed_in(control, org, source["id"]), server="https://evil.test")
    assert r.status_code == 400 and slug(r) == "oauth-code-invalid" and r.json()["source_id"] == source["id"]
    assert "evil" not in r.text and len(exchange.seen) == count
    assert ("source.oauth_refused", {"provider": "hubspot", "reason": "server_invalid"}) in await audit_of(
        control, org["id"]
    )


async def test_a_value_the_callback_names_is_checked_and_passed_on(
    control: Any, org: dict[str, Any], exchange: Exchange, provider: Provider
) -> None:
    """ADR-0133: QuickBooks names the company in the callback; control-api passes one that fits on, refuses others."""
    realm = Kept(re.compile(r"^[0-9]{1,32}$"), "4620816365175201", "callback")
    control.state.oauth_providers["hubspot"] = dataclasses.replace(provider, keep={"realmId": realm})
    source = await oauth_source(control, org)
    r = await finish(control, org, await signed_in(control, org, source["id"]), realmId="4620816365175201")
    assert r.status_code == 200, r.text
    assert exchange.seen[-1][0].callback == {"realmId": "4620816365175201"}
    count = len(exchange.seen)
    for given in ({}, {"realmId": "46/../20"}):
        r = await finish(control, org, await signed_in(control, org, source["id"]), **given)
        assert r.status_code == 400 and slug(r) == "oauth-code-invalid" and len(exchange.seen) == count
    assert ("source.oauth_refused", {"provider": "hubspot", "reason": "callback_invalid"}) in await audit_of(
        control, org["id"]
    )


async def shop_setting(control: Any, source_id: str, shop: str) -> None:
    """The source's settings name its shop, as S-03's form does for a connector whose spec asks for one."""
    async with control.state.db.platform_tx() as s:
        row = await s.get(Source, uuid.UUID(source_id))
        assert row is not None
        row.config = {**row.config, "settings": {"shop": shop}}


async def test_an_account_hosts_sign_in_is_at_the_sources_shop_and_the_callback_must_name_it(
    control: Any, org: dict[str, Any], exchange: Exchange, provider: Provider
) -> None:
    """ADR-0136: Shopify signs each shop in at its own host. The start sends the browser to the shop the source names
    (none named: refused before a state is kept); the callback must name that shop again, and its origin goes to the
    acquire worker as the server the code is exchanged at."""
    host = AccountHost(
        "shop", "shop", re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$"), "dcs-example.myshopify.com"
    )
    control.state.oauth_providers["hubspot"] = dataclasses.replace(
        provider,
        authorize_url="https://dcs-example.myshopify.com/admin/oauth/authorize",
        token_url="https://dcs-example.myshopify.com/admin/oauth/access_token",
        account_host=host,
    )
    source = await oauth_source(control, org)
    r = await start(control, org, source["id"])
    assert r.status_code == 409 and slug(r) == "oauth-account-needed", r.text

    await shop_setting(control, source["id"], "kesari-naturals.myshopify.com")
    r = await start(control, org, source["id"])
    assert r.status_code == 200, r.text
    url = r.json()["authorize_url"]
    assert url.startswith("https://kesari-naturals.myshopify.com/admin/oauth/authorize?")
    r = await finish(control, org, query_of(url)["state"], server="Kesari-Naturals.myshopify.com")
    assert r.status_code == 200, r.text
    assert exchange.seen[-1][0].server == "https://kesari-naturals.myshopify.com"

    count = len(exchange.seen)
    for given in ({"server": "another-shop.myshopify.com"}, {"server": "evil.test"}, {}):
        r = await finish(control, org, await signed_in(control, org, source["id"]), **given)
        assert r.status_code == 400 and slug(r) == "oauth-code-invalid" and len(exchange.seen) == count
    assert ("source.oauth_refused", {"provider": "hubspot", "reason": "server_invalid"}) in await audit_of(
        control, org["id"]
    )


SELLER_SPEC: dict[str, Any] = {
    **SPEC,
    "connector": "sellerly",
    "auth": [{"type": "oauth2", "provider": "amazon"}],
}


async def test_a_vendor_that_approves_apps_first_keeps_its_sources_waiting_until_the_app_is_set_up(
    control: Any, org: dict[str, Any], exchange: Exchange, cluster: Any
) -> None:
    """ADR-0137: Amazon approves DCS's app before any call. Until its client ID and app ID are in the panel, S-03 sees
    the connector waiting and a sign-in is refused before a state is kept; then the sign-in page gets the app ID in
    place of the client ID, and the seller the callback names goes to the acquire worker."""
    await seed_connector(cluster, SELLER_SPEC)
    actor = Actor.system("test")
    r = await control.client.get("/v1/connectors/sellerly", headers=org["headers"])
    assert r.status_code == 200 and r.json()["auth"][0]["awaiting_approval"] is True
    created = await control.client.post(
        "/v1/sources",
        json={"channel": "api", "connector": "sellerly", "name": "Seller", "auth_type": "oauth2", "settings": {},
              "streams": []},
        headers=org["headers"],
    )  # fmt: skip
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]
    r = await start(control, org, source_id, provider="amazon")
    assert r.status_code == 503 and slug(r) == "oauth-awaiting-approval", r.text
    try:
        await control.state.config.set(
            oauth_client_id_key("amazon"), "amzn1.application-oa2-client.x", actor=actor
        )
        r = await start(control, org, source_id, provider="amazon")
        assert r.status_code == 503 and slug(r) == "oauth-awaiting-approval"  # the app ID is still missing
        await control.state.config.set(oauth_app_id_key("amazon"), "amzn1.sp.solution.cassette", actor=actor)
        r = await control.client.get("/v1/connectors/sellerly", headers=org["headers"])
        assert r.json()["auth"][0]["awaiting_approval"] is None
        r = await start(control, org, source_id, provider="amazon")
        assert r.status_code == 200, r.text
        url = r.json()["authorize_url"]
        assert url.startswith("https://sellercentral.amazon.in/apps/authorize/consent?")
        query = query_of(url)
        assert query["application_id"] == "amzn1.sp.solution.cassette" and "client_id" not in query
        r = await finish(control, org, query["state"], selling_partner_id="A3CASSETTESELLER")
        assert r.status_code == 200, r.text
        assert exchange.seen[-1][0].callback == {"selling_partner_id": "A3CASSETTESELLER"}
    finally:
        await control.state.config.reset(oauth_client_id_key("amazon"), actor=actor)
        await control.state.config.reset(oauth_app_id_key("amazon"), actor=actor)
