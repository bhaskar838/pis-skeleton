"""A warehouse as a source (P5-T1f, ADR-0173): a database asked over its vendor's HTTPS address, on the sessions the
worker guards, and signed in with the owner's own account there. BigQuery against its stand-in (``bigquery_api``):
control-api's routes make the source and start the sign-in, the worker exchanges the code, checks, looks, refreshes and
probes, with its own Control DB login."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from bigquery_api import PROJECT, Google, of
from pydantic import SecretStr
from temporalio.exceptions import ApplicationError

from acquire_worker.activities import SyncActivities
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import RefreshTokenInput
from acquire_worker.credentials import transit_key
from acquire_worker.discovery import DiscoveryActivities
from acquire_worker.egress import EgressPolicy
from acquire_worker.oauth import OAUTH_SECRETS, OAuthActivities
from acquire_worker.tokens import TokenActivities
from acquire_worker.worker import record_versions
from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.config.catalog import oauth_client_id_key, oauth_client_secret_key
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import Source
from dcs_connector_bigquery import BigQuery
from dcs_connector_sdk.sql.naming import stream_name
from dcs_contracts.workflows import (
    CHECK_SOURCE_WORKFLOW,
    DISCOVER_SOURCE_WORKFLOW,
    EXCHANGE_CODE_WORKFLOW,
    ServerCertificateInput,
    TokenInput,
)
from dcs_vault import Vault

pytestmark = pytest.mark.integration

MARCH = datetime(2026, 3, 1, tzinfo=UTC)
CODE = "4/owner-signs-in"
PLANS = stream_name("shop", "plans")


@dataclass
class Stack:
    google: Google
    sync: SyncActivities
    oauth: OAuthActivities
    tokens: TokenActivities
    policies: list[EgressPolicy]


@pytest.fixture
async def stack(control: Any, cluster: Any) -> AsyncIterator[Stack]:
    google, policies = Google(), list[EgressPolicy]()
    fields = [of("id", "INTEGER", "REQUIRED"), of("name", "STRING"), of("updated_at", "TIMESTAMP")]
    rows = [{"id": n, "name": f"Plan {n}", "updated_at": MARCH + timedelta(days=n)} for n in range(1, 4)]
    keyed = {"tableConstraints": {"primaryKey": {"columns": ["id"]}}}
    google.put("shop", "plans", fields, rows, extra=keyed)

    def session(policy: EgressPolicy) -> requests.Session:
        policies.append(policy)
        return google.session()

    def adapter(policy: EgressPolicy) -> Google:
        policies.append(policy)
        return google

    actor, url = Actor.system("test"), cluster.control("dcs_control_acquire")
    await control.state.config.set(oauth_client_id_key("google"), "dcs-app", actor=actor)
    await control.state.config.set_secret(oauth_client_secret_key("google"), "app-secret", actor=actor)
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    registry = ConnectorRegistry({}, {"bigquery": BigQuery})
    await record_versions(db, registry)
    vault = Vault(build_key_service(settings))
    apps = ConfigRegistry(db, settings, lambda: vault, values_only=True, secret_prefix=OAUTH_SECRETS, ttl_s=0)
    oauth = OAuthActivities(settings, db, vault, apps, registry, transit_key(settings), adapters=adapter)
    values = ConfigRegistry(db, settings, lambda: None, values_only=True)
    nothing_to_store = cast(Any, None)
    sync = SyncActivities(settings, db, vault, nothing_to_store, values, registry, sessions=session)
    tokens = TokenActivities(oauth, sessions=session)
    handlers = control.state.workflows.handlers
    handlers |= {
        EXCHANGE_CODE_WORKFLOW: oauth.exchange_code,
        CHECK_SOURCE_WORKFLOW: sync.check_source,
        DISCOVER_SOURCE_WORKFLOW: DiscoveryActivities(sync).discover_source,
    }
    yield Stack(google, sync, oauth, tokens, policies)
    for name in (EXCHANGE_CODE_WORKFLOW, CHECK_SOURCE_WORKFLOW, DISCOVER_SOURCE_WORKFLOW):
        handlers.pop(name, None)
    await control.state.config.reset(oauth_client_id_key("google"), actor=actor)
    await control.state.config.clear_secret(oauth_client_secret_key("google"), actor=actor)
    await db.dispose()
    google.gone()


async def test_an_owner_signs_in_with_google_and_dcs_looks_at_the_projects_tables(
    control: Any, stack: Stack
) -> None:
    token, org = await control.signup("Warehouse Co", "IN")
    headers, google = control.auth(token, org["id"]), stack.google

    async def call(method: str, path: str, status: int = 200, **kw: Any) -> Any:
        r = await control.client.request(method, path, headers=headers, **kw)
        assert r.status_code == status, r.text
        return r.json()

    body = {
        "channel": "database",
        "connector": "bigquery",
        "name": "Analytics",
        "auth_type": "oauth2",
        "settings": {"project": PROJECT},
    }
    src = await call("POST", "/v1/sources", 201, json=body)
    url = f"/v1/sources/{src['id']}"
    assert src["status"] == "needs_reauth" and src["database"]["credential"] is False

    async def sign_in() -> Any:
        started = await call("GET", "/v1/oauth/google/start", params={"source_id": src["id"]})
        asked = parse_qs(urlsplit(started["authorize_url"]).query)
        assert asked["scope"] == ["https://www.googleapis.com/auth/bigquery.readonly"]
        google.code = CODE
        back = {"state": asked["state"][0], "code": CODE}
        return await call("GET", "/v1/oauth/callback", params=back)

    done = await sign_in()
    assert done["status"] == "active" and done["database"]["credential"] is True
    assert (await call("POST", f"{url}/check"))["ok"] is True
    held = (await call("POST", f"{url}/discover"))["tables"]["tables"]
    [plans] = [t for t in held if t["stream"] == PLANS]
    assert plans["key"] == ["id"] and plans["estimated_rows"] == 3
    await call("PATCH", url, json={"tables": [{"stream": PLANS, "cursor": "updated_at"}]})

    # every connection was made for Google's two hosts, or for its token address alone
    vendor = {"bigquery.googleapis.com", "oauth2.googleapis.com"}
    assert {p.hosts for p in stack.policies} == {frozenset(vendor), frozenset({"oauth2.googleapis.com"})}

    # the token lifecycle is an API source's (ADR-0123): refreshed before its end, refused once taken back
    of_token = TokenInput(org["id"], org["tenant_id"], src["id"])
    assert (await stack.tokens.refresh_token(RefreshTokenInput(of_token))).status == "fresh"
    assert (await stack.tokens.probe_token(of_token)).status == "ok"
    google.tokens.clear()
    assert (await stack.tokens.probe_token(of_token)).status == "refused"
    assert (await stack.tokens.refresh_token(RefreshTokenInput(of_token, force=True))).status == "refreshed"
    assert (await stack.tokens.probe_token(of_token)).status == "ok"
    google.refresh = None
    refused = await stack.tokens.refresh_token(RefreshTokenInput(of_token, force=True))
    assert (refused.status, refused.reason) == ("refused", "refresh_refused")

    # nobody trusts a certificate for it: control-api refuses, and so does the worker
    r = await control.client.post(f"{url}/certificate", headers=headers)
    assert r.status_code == 409 and r.json()["type"].endswith("vendors-certificate")
    with pytest.raises(ApplicationError, match="nobody pins"):
        await DiscoveryActivities(stack.sync).server_certificate(
            ServerCertificateInput(org["id"], org["tenant_id"], src["id"], str(uuid.uuid4()))
        )
    assert google.other_than_reading() == []
    async with control.state.db.platform_tx() as s:
        kept = await s.get(Source, uuid.UUID(src["id"]))
    assert kept.config["tables"] == [{"stream": PLANS, "key": [], "cursor": "updated_at"}]
