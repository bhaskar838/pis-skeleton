"""Webhook intake (P4-T6c, ADR-0127) on a real Control DB and MinIO: a hook is kept as it came in the source's inbox,
with its signature header and nothing else, and ``WebhookWorkflow`` is signalled with its key; every way a source has
no hooks answers the same 404, another organisation's source included; unsigned, too large and too many are refused
before anything is kept; a source that takes nothing now is answered and nothing is kept; a store or Temporal that
cannot be reached asks the vendor to send it again. The acquire worker's side (the signature, the records) is
``acquire_worker/tests``'s."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError
from sqlalchemy import insert

from control_api import hooks
from control_api.audit import Actor
from control_api.models import Credential, Source
from control_api.testing import seed_connector
from dcs_contracts.workflows import (
    WEBHOOK_WORKFLOW,
    WebhookInput,
    inbox_key,
    inbox_prefix,
    read_inbox_document,
    webhook_workflow_id,
)

pytestmark = pytest.mark.integration

BUCKET = "dcs-test"
HEADER = "X-Hooky-Signature"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "hooky",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {"name": "orders", "title": "Orders", "primary_key": ["id"], "cursor_field": None, "default": True},
        {
            "name": "refunds",
            "title": "Refunds",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
        },
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
    "webhooks": {
        "streams": ["orders"],
        "signature": {"scheme": "hmac_sha256_body", "header": HEADER, "encoding": "hex", "secret": "source"},
    },
}
QUIET = {k: v for k, v in SPEC.items() if k != "webhooks"} | {"connector": "quiet"}
SIGNED = {HEADER: "ab" * 32, "Content-Type": "application/json"}


@pytest.fixture
async def connectors(cluster: Any) -> None:
    await seed_connector(cluster, SPEC)
    await seed_connector(cluster, QUIET)


@pytest.fixture
async def org(control: Any, connectors: None) -> dict[str, Any]:
    token, o = await control.signup("Hooky Traders", "IN")
    return {"id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


async def source(
    control: Any,
    org: dict[str, Any],
    *,
    connector: str = "hooky",
    channel: str = "api",
    status: str = "active",
    secret: bool = True,
) -> str:
    """A source as connecting it and making its webhook secret leave it (the sealed secret stands in)."""
    source_id, org_id = uuid.uuid4(), uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=org_id,
                catalog_id=connector,
                channel=channel,
                name=f"Hooky {source_id.hex[:6]}",
                config={"auth_type": "api_key", "settings": {}, "streams": []},
                status=status,
            )
        )
        if secret:
            await s.execute(
                insert(Credential).values(
                    org_id=org_id,
                    source_id=source_id,
                    kind="webhook_secret",
                    ciphertext=b"sealed",
                    nonce=b"n" * 12,
                    aad=f"dcs:v1:{org['tenant']}:webhook_secret:{source_id}",
                )
            )
    return str(source_id)


def url(org: dict[str, Any], src: str, connector: str = "hooky") -> str:
    return f"/v1/hooks/{connector}/{org['id']}/{src}"


def inbox(control: Any, org: dict[str, Any], src: str) -> list[str]:
    prefix = inbox_prefix(control.settings.s3_staging_prefix, org["tenant"], src)
    found = control.store.client.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])
    return sorted(o["Key"] for o in found)


async def test_a_hook_is_kept_as_it_came_and_its_workflow_signalled(
    control: Any, org: dict[str, Any]
) -> None:
    src = await source(control, org)
    body = b'{"event":"order.updated","amount":1.10}'
    r = await control.client.post(url(org, src), content=body, headers=SIGNED | {"X-Vendor-Trace": "t-1"})
    assert r.status_code == 202 and r.content == b""
    key = inbox_key(control.settings.s3_staging_prefix, org["tenant"], src, hashlib.sha256(body).hexdigest())
    assert inbox(control, org, src) == [key]
    obj = control.store.client.get_object(Bucket=BUCKET, Key=key)
    kept, headers, _ = read_inbox_document(obj["Body"].read())
    assert kept == body  # the bytes the signature covers, exactly
    assert headers == {HEADER.lower(): "ab" * 32, "content-type": "application/json"}  # nothing else
    tags = control.store.client.get_object_tagging(Bucket=BUCKET, Key=key)["TagSet"]
    assert tags == [{"Key": "dcs-transient", "Value": "inbox"}]
    signal = control.state.workflows.signalled[-1]
    assert signal == (
        WEBHOOK_WORKFLOW,
        WebhookInput(org["id"], org["tenant"], src, batch_seconds=30),
        webhook_workflow_id(org["tenant"], src),
        key,
    )

    again = await control.client.post(url(org, src), content=body, headers=SIGNED)
    assert again.status_code == 202 and inbox(control, org, src) == [key]  # the same body is one object


async def test_every_way_a_source_has_no_hooks_is_the_same_404(control: Any, org: dict[str, Any]) -> None:
    _, other = await control.signup("Elsewhere Traders", "IN")
    theirs = await source(control, {"id": other["id"], "tenant": other["tenant_id"]})
    mine = await source(control, org)
    paths = [
        url(org, str(uuid.uuid4())),  # no such source
        url(org, theirs),  # another organisation's source, under this one's ID
        f"/v1/hooks/hooky/{other['id']}/{mine}",  # this one's source, under another's ID
        url(org, await source(control, org, status="deleted")),
        url(org, await source(control, org, channel="upload")),
        url(org, mine, connector="quiet"),  # not the source's connector
        url(
            org, await source(control, org, connector="quiet"), connector="quiet"
        ),  # a connector without hooks
        url(org, await source(control, org, secret=False)),  # no webhook secret made
    ]
    before = len(control.state.workflows.signalled)
    answers = [await control.client.post(path, content=b"{}", headers=SIGNED) for path in paths]
    assert [a.status_code for a in answers] == [404] * len(paths)
    bodies = [{k: v for k, v in a.json().items() if k != "instance"} for a in answers]
    assert all(b == bodies[0] for b in bodies)  # nothing but the path tells one way from another
    assert len(control.state.workflows.signalled) == before
    assert inbox(control, org, mine) == []
    malformed = await control.client.post(
        f"/v1/hooks/Hooky/{org['id']}/{mine}", content=b"{}", headers=SIGNED
    )
    assert malformed.status_code == 422


async def test_an_unsigned_hook_is_refused(control: Any, org: dict[str, Any]) -> None:
    src = await source(control, org)
    r = await control.client.post(url(org, src), content=b"{}", headers={"Content-Type": "application/json"})
    assert r.status_code == 401 and r.json()["type"].endswith("/webhook-unsigned")
    assert inbox(control, org, src) == []


async def test_a_hook_too_large_is_refused_before_it_is_kept(
    control: Any, org: dict[str, Any], panel: Any
) -> None:
    await panel("wheels.webhook_max_kib", 16)
    src = await source(control, org)
    r = await control.client.post(url(org, src), content=b"x" * (16 * 1024 + 1), headers=SIGNED)
    assert r.status_code == 413 and r.json()["type"].endswith("/webhook-too-large")
    assert inbox(control, org, src) == []
    fits = await control.client.post(url(org, src), content=b"x" * (16 * 1024), headers=SIGNED)
    assert fits.status_code == 202


async def test_too_many_hooks_a_minute_are_refused(
    control: Any, org: dict[str, Any], panel: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await panel("wheels.webhooks_per_minute", 10)
    minute = [1_800_000_000.0]
    monkeypatch.setattr(hooks, "clock", lambda: minute[0])
    src = await source(control, org)
    for n in range(10):
        r = await control.client.post(url(org, src), content=f'{{"n":{n}}}'.encode(), headers=SIGNED)
        assert r.status_code == 202
    refused = await control.client.post(url(org, src), content=b'{"n":10}', headers=SIGNED)
    assert refused.status_code == 429 and refused.headers["retry-after"] == "60"
    assert len(inbox(control, org, src)) == 10
    minute[0] += 60
    assert (await control.client.post(url(org, src), content=b'{"n":11}', headers=SIGNED)).status_code == 202


async def test_a_source_that_takes_nothing_now_is_answered_and_nothing_kept(
    control: Any, org: dict[str, Any]
) -> None:
    before = len(control.state.workflows.signalled)
    for status in ("paused", "needs_reauth", "error"):
        src = await source(control, org, status=status)
        r = await control.client.post(url(org, src), content=b"{}", headers=SIGNED)
        assert r.status_code == 202 and inbox(control, org, src) == []
    assert len(control.state.workflows.signalled) == before


class Unreachable:
    """An object store the API cannot reach."""

    def put_object(self, **_: object) -> None:
        raise EndpointConnectionError(endpoint_url="http://store.invalid")


async def test_a_hook_that_cannot_be_kept_is_sent_again(
    control: Any, org: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    src = await source(control, org)
    monkeypatch.setattr(control.state, "s3", Unreachable())
    r = await control.client.post(url(org, src), content=b'{"n":1}', headers=SIGNED)
    assert r.status_code == 503 and r.json()["type"].endswith("/webhook-not-kept")
    monkeypatch.undo()

    control.state.workflows.unavailable.add(WEBHOOK_WORKFLOW)
    try:
        r = await control.client.post(url(org, src), content=b'{"n":2}', headers=SIGNED)
    finally:
        control.state.workflows.unavailable.discard(WEBHOOK_WORKFLOW)
    assert r.status_code == 503  # the vendor sends it again; the object waits for the staging lifecycle


async def test_connectors_say_which_take_webhooks_and_a_secret_needs_them(
    control: Any, org: dict[str, Any]
) -> None:
    hooky = (await control.client.get("/v1/connectors/hooky", headers=org["headers"])).json()
    assert hooky["webhooks"] == {"streams": ["orders"], "header": HEADER}
    quiet = (await control.client.get("/v1/connectors/quiet", headers=org["headers"])).json()
    assert quiet["webhooks"] is None
    src = await source(control, org, connector="quiet", secret=False)
    r = await control.client.post(f"/v1/sources/{src}/webhook-secret", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/no-webhooks")
