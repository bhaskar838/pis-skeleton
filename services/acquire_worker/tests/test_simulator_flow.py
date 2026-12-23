"""The vendor simulator end to end (P4-T5b2, ADR-0122 §8): control-api's start and callback, the simulator's sign-in
page, ``acquire.exchange_code`` through the real egress guard to the simulator's token endpoint, then
``acquire.check_source`` reading the connector's cassette from the simulator with the tokens it issued, and refused
once they are revoked there. The deployment names the simulator (``vendor_simulator_url``) and lets the worker reach
its private address (``acquire_private_hosts``), as compose does; no panel app is set: the simulator's own is used.
Then the token lifecycle's activities (P4-T5c, ADR-0123) against it: a token far from expiry left alone, one due
refreshed and sealed again, an expired one refused by the probe and mended by a forced refresh, a revoked sign-in
refused for good, a paused source not probed, a deleted one gone."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from pydantic import SecretStr
from sqlalchemy import select, update
from temporalio.exceptions import ApplicationError

from acquire_worker.activities import SyncActivities
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import RefreshTokenInput
from acquire_worker.credentials import transit_key
from acquire_worker.oauth import OAUTH_SECRETS, OAuthActivities
from acquire_worker.tokens import TOKEN_PROBE_MINUTES, TOKEN_REFRESH_MINUTES, TokenActivities
from acquire_worker.worker import record_versions
from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import Credential, Source
from control_api.state import WorkflowUnavailableError
from dcs_connector_sdk import simulator
from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.testing import cassette, interaction
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.workflows import (
    EXCHANGE_CODE_WORKFLOW,
    CheckSourceInput,
    ExchangeCodeInput,
    ExchangeCodeResult,
    TokenInput,
)
from dcs_vault import Vault

pytestmark = pytest.mark.integration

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


class _Bearer(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.token}"
        return r


class Pipedesk(RestConnector):
    id = "pipedesk"
    version = "1.0.0"
    BASE_URL = "https://api.pipedesk.test/crm"
    SPEC_DOC = SPEC
    START_SETTING = None
    CHECK = ("/v1/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "contacts": RestStream("/v1/contacts", "data", "single_page")
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return _Bearer(cfg.credentials["access_token"])


@pytest.fixture
def sim() -> Iterator[tuple[simulator.Simulator, str]]:
    # The connector's path at the vendor (/crm) is kept under /api/pipedesk, as its cassettes hold it.
    me = cassette("pipedesk", interaction("/crm/v1/me", json={"id": "portal-1"}))
    state = simulator.Simulator(cassettes={"pipedesk": (me,)})
    server = simulator.serve(state, "127.0.0.1", 0)
    yield state, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
async def stack(
    control: Any, cluster: Any, sim: tuple[simulator.Simulator, str], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[OAuthActivities, SyncActivities]]:
    _, url = sim
    monkeypatch.setattr(
        control.state, "settings", control.state.settings.model_copy(update={"vendor_simulator_url": url})
    )
    db_url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(
        update={
            "control_db_url": SecretStr(db_url),
            "vendor_simulator_url": url,
            "acquire_private_hosts": ["127.0.0.1"],
        }
    )
    db = Database(db_url, pool_size=2)
    registry = ConnectorRegistry({"pipedesk": Pipedesk})
    await record_versions(db, registry)
    vault = Vault(build_key_service(settings))
    secrets_only = ConfigRegistry(db, settings, lambda: vault, values_only=True, secret_prefix=OAUTH_SECRETS)
    oauth = OAuthActivities(settings, db, vault, secrets_only, registry, transit_key(settings))
    sync = SyncActivities(
        settings,
        db,
        vault,
        cast(Any, None),  # a check uploads nothing
        ConfigRegistry(db, settings, lambda: None, values_only=True),
        registry,
    )

    async def run(inp: ExchangeCodeInput) -> ExchangeCodeResult:
        try:
            return await oauth.exchange_code(inp)
        except ApplicationError as exc:
            raise WorkflowUnavailableError(EXCHANGE_CODE_WORKFLOW) from exc

    control.state.workflows.handlers[EXCHANGE_CODE_WORKFLOW] = run
    yield oauth, sync
    control.state.workflows.handlers.pop(EXCHANGE_CODE_WORKFLOW, None)
    await db.dispose()


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Simulated Partners", "IN")
    return {"id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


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


async def at_the_vendor(control: Any, org: dict[str, Any], source_id: str, decision: str) -> dict[str, str]:
    """Start the sign-in, follow the browser to the simulator's page and press ``decision``: where it sends the
    browser back, as the query the web app's callback receives."""
    r = await control.client.get(
        "/v1/oauth/hubspot/start", params={"source_id": source_id}, headers=org["headers"]
    )
    assert r.status_code == 200, r.text
    page = await asyncio.to_thread(requests.get, r.json()["authorize_url"], timeout=5)
    assert page.status_code == 200 and "Allow" in page.text, page.text
    pressed = await asyncio.to_thread(
        requests.get, r.json()["authorize_url"] + f"&decision={decision}", allow_redirects=False, timeout=5
    )
    assert pressed.status_code == 302
    back = urlsplit(pressed.headers["Location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == control.settings.oauth_redirect_uri
    return {k: v[0] for k, v in parse_qs(back.query).items()}


async def test_a_sign_in_at_the_simulator_is_exchanged_and_its_tokens_read_the_cassettes(
    control: Any,
    org: dict[str, Any],
    sim: tuple[simulator.Simulator, str],
    stack: tuple[OAuthActivities, SyncActivities],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    state, url = sim
    _, sync = stack
    source_id = await oauth_source(control, org)

    r = await control.client.get(
        "/v1/oauth/hubspot/start", params={"source_id": source_id}, headers=org["headers"]
    )
    authorize = urlsplit(r.json()["authorize_url"])
    assert f"{authorize.scheme}://{authorize.netloc}{authorize.path}" == f"{url}/oauth/hubspot/authorize"
    assert parse_qs(authorize.query)["client_id"] == [simulator.CLIENT_ID]

    back = await at_the_vendor(control, org, source_id, "allow")
    done = await control.client.get("/v1/oauth/callback", params=back, headers=org["headers"])
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "active" and done.json()["api"]["credential"] is True
    [issued] = state.access  # the one access token the simulator issued is the one DCS holds
    async with control.state.db.platform_tx() as s:
        cred = await s.scalar(select(Credential).where(Credential.source_id == uuid.UUID(source_id)))
    assert cred is not None and cred.kind == "oauth_token" and issued.encode() not in cred.ciphertext

    check = CheckSourceInput(org["id"], org["tenant"], source_id)
    assert (await sync.check_source(check)).ok is True
    assert state.revoke("hubspot") >= 1  # revoked at the vendor
    refused = await sync.check_source(check)
    assert (refused.ok, refused.reason) == (False, "unauthorized")

    logged = " ".join(
        f"{rec.getMessage()} {json.dumps(rec.__dict__, default=str)}"
        for rec in caplog.records
        if not rec.name.startswith(
            ("httpx", "httpcore", "urllib3")
        )  # the test's own clients print their URLs
    )
    assert back["code"] not in logged and back["state"] not in logged and issued not in logged


async def test_a_sign_in_denied_at_the_simulator_stores_nothing(
    control: Any, org: dict[str, Any], stack: tuple[OAuthActivities, SyncActivities]
) -> None:
    source_id = await oauth_source(control, org)
    back = await at_the_vendor(control, org, source_id, "deny")
    assert back["error"] == "access_denied" and "code" not in back
    r = await control.client.get("/v1/oauth/callback", params=back, headers=org["headers"])
    assert r.status_code == 400 and r.json()["reason"] == "access_denied"
    assert r.json()["source_id"] == source_id
    async with control.state.db.platform_tx() as s:
        assert (
            await s.scalar(select(Credential.id).where(Credential.source_id == uuid.UUID(source_id))) is None
        )


async def sealed(control: Any, source_id: str) -> bytes:
    async with control.state.db.platform_tx() as s:
        cred = await s.scalar(select(Credential).where(Credential.source_id == uuid.UUID(source_id)))
    assert cred is not None
    return bytes(cred.ciphertext)


async def set_status(control: Any, source_id: str, status: str) -> None:
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(source_id)).values(status=status))


async def test_the_token_lifecycle_keeps_a_sign_in_usable_until_the_vendor_revokes_it(
    control: Any,
    org: dict[str, Any],
    sim: tuple[simulator.Simulator, str],
    stack: tuple[OAuthActivities, SyncActivities],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    state, _ = sim
    oauth, _ = stack
    source_id = await oauth_source(control, org)
    back = await at_the_vendor(control, org, source_id, "allow")
    assert (
        await control.client.get("/v1/oauth/callback", params=back, headers=org["headers"])
    ).status_code == 200
    token = TokenInput(org["id"], org["tenant"], source_id)
    later = timedelta()
    tokens = TokenActivities(oauth, clock=lambda: datetime.now(UTC) + later)

    # Thirty minutes to go: nothing to do, the vendor is not asked. Each answer carries the panel's minutes.
    fresh = await tokens.refresh_token(RefreshTokenInput(token))
    assert (fresh.status, fresh.can_refresh) == ("fresh", True) and len(state.access) == 1
    assert (fresh.ahead_minutes, fresh.probe_minutes) == (10, 5)
    assert (await tokens.probe_token(token)).status == "ok"

    # Refresh 40 minutes ahead on the panel: thirty to go is due, and the probe answers its new interval.
    actor = Actor.system("test")
    await control.state.config.set(TOKEN_REFRESH_MINUTES, 40, actor=actor)
    await control.state.config.set(TOKEN_PROBE_MINUTES, 2, actor=actor)
    oauth.config.invalidate()
    try:
        early = await tokens.refresh_token(RefreshTokenInput(token))
        assert (early.status, early.ahead_minutes, early.probe_minutes) == ("refreshed", 40, 2)
        assert (await tokens.probe_token(token)).probe_minutes == 2
    finally:
        await control.state.config.reset(TOKEN_REFRESH_MINUTES, actor=actor)
        await control.state.config.reset(TOKEN_PROBE_MINUTES, actor=actor)
        oauth.config.invalidate()

    # Due (25 minutes on): refreshed, the new set sealed in place of the old; the static refresh token kept.
    before = await sealed(control, source_id)
    later = timedelta(minutes=25)
    due = await tokens.refresh_token(RefreshTokenInput(token))
    assert due.status == "refreshed" and due.can_refresh and len(state.access) == 3
    assert due.expires_at is not None and datetime.fromisoformat(due.expires_at) > datetime.now(UTC) + later
    assert await sealed(control, source_id) != before and len(state.refresh) == 1
    assert (await tokens.probe_token(token)).status == "ok"

    # The access token expired at the vendor: the probe is refused, a forced refresh mends it.
    clock = state.clock
    state.clock = lambda: clock() + 3600
    assert (await tokens.probe_token(token)).status == "refused"
    assert (await tokens.refresh_token(RefreshTokenInput(token, force=True))).status == "refreshed"
    assert (await tokens.probe_token(token)).status == "ok"
    issued = list(state.access)

    # Revoked at the vendor: the probe and the refresh are refused; only a new sign-in helps.
    assert state.revoke("hubspot") >= 1
    assert (await tokens.probe_token(token)).status == "refused"
    refused = await tokens.refresh_token(RefreshTokenInput(token, force=True))
    assert (refused.status, refused.reason) == ("refused", "refresh_refused")

    # Paused: not probed. Deleted: nothing to keep.
    await set_status(control, source_id, "paused")
    assert (await tokens.probe_token(token)).status == "paused"
    await set_status(control, source_id, "deleted")
    assert (await tokens.probe_token(token)).status == "gone"
    assert (await tokens.refresh_token(RefreshTokenInput(token, force=True))).status == "gone"

    logged = " ".join(
        f"{rec.getMessage()} {json.dumps(rec.__dict__, default=str)}"
        for rec in caplog.records
        if not rec.name.startswith(("httpx", "httpcore", "urllib3"))
    )
    secrets_seen = [*issued, *state.refresh, simulator.CLIENT_SECRET]
    assert not [t for t in secrets_seen if t in logged]
