"""API sources (P4-T5a, ADR-0118) on a real Control DB: connecting one, the checks against the connector's spec, a
credential that is not stored, changing settings, streams and the credential, and the write-only rule: no response,
log line, audit detail or stored column holds a secret field. The acquire worker is a stand-in that opens the box
with the test transit key (its own activity is tested in ``acquire_worker/tests/test_credentials.py``)."""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select, update

from control_api.models import AuditEvent, Credential, Source
from control_api.testing import TRANSIT_PRIVATE, seed_connector
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    STORE_CREDENTIAL_WORKFLOW,
    StoreCredentialInput,
    StoreCredentialResult,
)
from dcs_vault import VaultIntegrityError, build_aad
from dcs_vault.transit import TransitBox, load_private, open_box

pytestmark = pytest.mark.integration

SECRET = "lk_SuperSecret0123456789"
SECRET_2 = "lk_RotatedSecret98765"
PASSWORD = "pw-NeverShown-4711"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "ledgerly",
    "version": "1.2.0",
    "auth": [
        {
            "type": "api_key",
            "fields": [
                {"name": "api_key", "title": "API key", "secret": True, "pattern": "^lk_[A-Za-z0-9]+$"}
            ],
        },
        {
            "type": "basic",
            "fields": [
                {"name": "username", "title": "User", "secret": False},
                {"name": "password", "title": "Password", "secret": True, "max_length": 40},
            ],
        },
        {"type": "oauth2", "provider": "ledgerly"},
    ],
    "config_schema": {
        "type": "object",
        "properties": {"start_date": {"type": "string", "title": "Read data from", "format": "date"}},
        "required": ["start_date"],
        "additionalProperties": False,
    },
    "streams": [
        {
            "name": "invoices",
            "title": "Invoices",
            "primary_key": ["id"],
            "cursor_field": "updated",
            "default": True,
        },
        {
            "name": "payments",
            "title": "Payments",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        },
        {
            "name": "journals",
            "title": "Journals",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
        },
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}
OLD = SPEC | {"version": "1.1.9", "streams": SPEC["streams"][:1]}  # an older version: never the one read


@dataclass
class Worker:
    """Stands in for the acquire worker's ``acquire.store_credential``: opens the box and keeps a credential row."""

    control: Any
    opened: list[tuple[StoreCredentialInput, dict[str, Any]]] = field(default_factory=list)
    stored: bool = True

    async def __call__(self, inp: StoreCredentialInput) -> StoreCredentialResult:
        aad = build_aad(inp.tenant_id, inp.kind, inp.source_id)
        fields = json.loads(open_box(load_private(TRANSIT_PRIVATE), TransitBox.from_text(inp.box), aad))
        self.opened.append((inp, fields))
        if not self.stored:
            return StoreCredentialResult(False)
        async with self.control.state.db.platform_tx() as s:
            earlier = await s.scalar(
                select(Credential.id).where(
                    Credential.source_id == uuid.UUID(inp.source_id), Credential.kind == inp.kind
                )
            )
            if earlier is None:
                s.add(
                    Credential(
                        org_id=uuid.UUID(inp.org_id),
                        source_id=uuid.UUID(inp.source_id),
                        kind=inp.kind,
                        ciphertext=b"sealed",
                        nonce=b"n" * 12,
                        aad=aad,
                    )
                )
        return StoreCredentialResult(True, rotated=earlier is not None, fields=len(fields))


@pytest.fixture
async def worker(control: Any, cluster: Any) -> AsyncIterator[Worker]:
    await seed_connector(cluster, OLD)
    await seed_connector(cluster, SPEC)
    w = Worker(control)
    control.state.workflows.handlers[STORE_CREDENTIAL_WORKFLOW] = w
    yield w
    control.state.workflows.handlers.pop(STORE_CREDENTIAL_WORKFLOW, None)


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Ledger Traders", "IN")
    return {"token": token, "org": o, "id": o["id"], "headers": control.auth(token, o["id"])}


def body(**over: Any) -> dict[str, Any]:
    return {
        "channel": "api",
        "connector": "ledgerly",
        "name": "Ledger",
        "auth_type": "api_key",
        "settings": {"start_date": "2026-01-01"},
        "streams": ["invoices"],
        "credentials": {"api_key": SECRET},
    } | over


async def audit_of(control: Any, org_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action.like("source.%"))
            .order_by(AuditEvent.id)
        )
    return [(a, d or {}) for a, d in rows.tuples()]


async def api_sources(control: Any, org: dict[str, Any]) -> list[dict[str, Any]]:
    r = await control.client.get("/v1/sources", params={"channel": "api"}, headers=org["headers"])
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def leaked(text: str, *secrets: str) -> list[str]:
    return [s for s in (secrets or (SECRET, SECRET_2, PASSWORD)) if s in text]


async def member(control: Any, o: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites", json={"email": email, "role": role}, headers=o["headers"]
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return control.auth(token, o["id"])  # type: ignore[no-any-return]


# ------------------------------------------------------------------------------------------------ connecting
async def test_connecting_an_api_source_passes_the_secret_on_sealed(
    control: Any, org: dict[str, Any], worker: Worker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    r = await control.client.post("/v1/sources", json=body(), headers=org["headers"])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["channel"] == "api" and out["status"] == "active" and out["name"] == "Ledger"
    api = out["api"]
    assert api["connector"] == "ledgerly" and api["auth_type"] == "api_key"
    assert api["settings"] == {"start_date": "2026-01-01"} and api["streams"] == ["invoices"]
    assert api["credential"] is True and api["credential_updated_at"] is not None
    assert "credentials" not in out and not leaked(r.text)

    # The worker got the fields, sealed for this tenant, kind and source, on the acquire queue.
    [(inp, fields)] = worker.opened
    tenant = org["org"]["tenant_id"]
    assert (inp.org_id, inp.tenant_id, inp.source_id, inp.kind) == (
        org["id"],
        tenant,
        out["id"],
        "source_auth",
    )
    assert fields == {"api_key": SECRET} and SECRET not in inp.box
    [(name, _, wf_id, queue)] = [s for s in control.state.workflows.started if out["id"] in s[2]]
    assert name == STORE_CREDENTIAL_WORKFLOW and queue == ACQUIRE_TASK_QUEUE
    assert wf_id.startswith(f"wf:credential:{tenant}:{out['id']}.")
    with pytest.raises(VaultIntegrityError):  # a box for this source opens for no other
        open_box(
            load_private(TRANSIT_PRIVATE),
            TransitBox.from_text(inp.box),
            build_aad(tenant, "source_auth", "x"),
        )

    # Stored and audited without a value, read back the same way.
    async with control.state.db.platform_tx() as s:
        src = await s.get(Source, uuid.UUID(out["id"]))
    assert src is not None and src.catalog_id == "ledgerly" and src.created_by is not None
    assert src.config == {
        "auth_type": "api_key",
        "settings": {"start_date": "2026-01-01"},
        "streams": ["invoices"],
    }
    events = await audit_of(control, org["id"])
    assert events == [
        (
            "source.created",
            {
                "channel": "api",
                "connector": "ledgerly",
                "version": "1.2.0",
                "auth_type": "api_key",
                "streams": 1,
            },
        ),
        ("source.credential_stored", {"kind": "source_auth", "fields": 1, "rotated": False}),
    ]
    assert [s["id"] for s in await api_sources(control, org)] == [out["id"]]
    one = await control.client.get(f"/v1/sources/{out['id']}", headers=org["headers"])
    assert one.json()["api"] == api and not leaked(one.text)
    assert not leaked(caplog.text) and not leaked(" ".join(str(rec.__dict__) for rec in caplog.records))


async def test_basic_auth_and_the_default_streams(control: Any, org: dict[str, Any], worker: Worker) -> None:
    r = await control.client.post(
        "/v1/sources",
        json=body(auth_type="basic", streams=[], credentials={"username": "asha", "password": PASSWORD}),
        headers=org["headers"],
    )
    assert r.status_code == 201, r.text
    assert r.json()["api"]["streams"] == [] and not leaked(r.text)
    assert worker.opened[-1][1] == {"username": "asha", "password": PASSWORD}
    assert "asha" not in r.text  # every credential field is write-only, the secret ones and the others


@pytest.mark.parametrize(
    ("over", "errors"),
    [
        ({"connector": "nobody"}, ["/connector: not a connector this release ships"]),
        (
            {"auth_type": "oauth2"},
            ["/credentials: an OAuth source signs in at the vendor, never with fields"],
        ),
        ({"auth_type": "bearer_token"}, ["/auth_type: not one of the connector's auths"]),
        ({"settings": {}}, ["/settings: required"]),
        ({"settings": {"start_date": "1 Jan"}}, ["/settings/start_date: format"]),
        ({"settings": {"start_date": "2026-01-01", "x": 1}}, ["/settings: additionalProperties"]),
        (
            {"settings": {"start_date": "2026-01-01", "pad": "x" * 17000}},
            ["/settings: larger than 16384 bytes"],
        ),
        ({"streams": ["invoices", "ledgers"]}, ["/streams/1: not one of the connector's streams"]),
        ({"streams": ["invoices", "invoices"]}, ["/streams: a stream named twice"]),
        ({"credentials": {}}, ["/credentials/api_key: required"]),
        ({"credentials": {"api_key": "sk_" + SECRET}}, ["/credentials/api_key: pattern"]),
        ({"credentials": {"api_key": 42}}, ["/credentials/api_key: a string"]),
        (
            {"credentials": {"api_key": SECRET, "extra": SECRET}},
            ["/credentials: only the auth type's fields"],
        ),
        (
            {"auth_type": "basic", "credentials": {"username": "a", "password": PASSWORD * 5}},
            ["/credentials/password: maxLength"],
        ),
    ],
)
async def test_sources_that_do_not_fit_the_spec_are_refused(
    control: Any, org: dict[str, Any], worker: Worker, over: dict[str, Any], errors: list[str]
) -> None:
    r = await control.client.post("/v1/sources", json=body(**over), headers=org["headers"])
    assert r.status_code == 422, r.text
    problem = r.json()
    assert problem["type"].endswith("/invalid-source") and problem["errors"] == errors
    assert not leaked(r.text) and await api_sources(control, org) == [] and worker.opened == []


@pytest.mark.parametrize(
    "over",
    [
        {"channel": "upload"},
        {"connector": "Ledgerly!"},
        {"name": "   "},
        {"credentials": None},
        {"credentials": {f"f{i}": SECRET for i in range(33)}},
        {"streams": ["x" * 65]},
        {"secret": SECRET},
    ],
)
async def test_bodies_that_are_not_a_source_are_refused(
    control: Any, org: dict[str, Any], worker: Worker, over: dict[str, Any]
) -> None:
    r = await control.client.post("/v1/sources", json=body(**over), headers=org["headers"])
    assert r.status_code == 422 and not leaked(r.text), r.text
    assert worker.opened == []


async def test_a_name_in_use_is_refused_before_anything_is_sent(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    assert (await control.client.post("/v1/sources", json=body(), headers=org["headers"])).status_code == 201
    r = await control.client.post("/v1/sources", json=body(name=" ledger "), headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/source-name-taken")
    assert len(worker.opened) == 1


async def test_a_credential_not_stored_withdraws_the_source(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    worker.stored = False
    r = await control.client.post("/v1/sources", json=body(), headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/credential-not-stored") and not leaked(r.text)
    assert await api_sources(control, org) == []
    control.state.workflows.handlers.pop(STORE_CREDENTIAL_WORKFLOW)  # the worker does not answer at all
    r = await control.client.post("/v1/sources", json=body(), headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/credential-not-stored")

    withdrawn = [a for a in await audit_of(control, org["id"]) if a[0] == "source.deleted"]
    assert withdrawn == [("source.deleted", {"reason": "credential-not-stored"})] * 2
    async with control.state.db.platform_tx() as s:
        rows = (
            await s.scalars(
                select(Source).where(Source.org_id == uuid.UUID(org["id"]), Source.channel == "api")
            )
        ).all()
        held = (
            await s.scalars(select(Credential.id).where(Credential.source_id.in_([x.id for x in rows])))
        ).all()
    assert [x.status for x in rows] == ["deleted", "deleted"] and held == []

    control.state.workflows.handlers[STORE_CREDENTIAL_WORKFLOW] = worker
    worker.stored = True  # the name is free again
    assert (await control.client.post("/v1/sources", json=body(), headers=org["headers"])).status_code == 201


async def test_without_a_transit_key_nothing_is_connected(
    control: Any, org: dict[str, Any], worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        control.state,
        "settings",
        control.state.settings.model_copy(update={"acquire_transit_public_key": ""}),
    )
    r = await control.client.post("/v1/sources", json=body(), headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/api-sources-unavailable")
    assert await api_sources(control, org) == [] and worker.opened == []


async def test_an_organisation_without_the_dpa_connects_nothing(control: Any, worker: Worker) -> None:
    token, o = await control.signup("Unsigned Traders", "IN", consent=False)
    r = await control.client.post("/v1/sources", json=body(), headers=control.auth(token, o["id"]))
    assert r.status_code == 409 and r.json()["type"].endswith("/consent-required")
    assert worker.opened == []


async def test_who_may_connect_a_source(control: Any, org: dict[str, Any], worker: Worker) -> None:
    for role in ("analyst", "viewer"):
        h = await member(control, org, role)
        assert (await control.client.post("/v1/sources", json=body(name=role), headers=h)).status_code == 403
    manager = await member(control, org, "data_manager")
    assert (await control.client.post("/v1/sources", json=body(), headers=manager)).status_code == 201
    assert len(worker.opened) == 1


# ------------------------------------------------------------------------------------------------ changing
async def connected(control: Any, org: dict[str, Any], **over: Any) -> dict[str, Any]:
    r = await control.client.post("/v1/sources", json=body(**over), headers=org["headers"])
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


async def test_changing_settings_streams_and_the_credential(
    control: Any, org: dict[str, Any], worker: Worker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    src = await connected(control, org)
    url = f"/v1/sources/{src['id']}"
    r = await control.client.patch(
        url, json={"settings": {"start_date": "2025-06-01"}}, headers=org["headers"]
    )
    assert r.status_code == 200 and r.json()["api"]["settings"] == {"start_date": "2025-06-01"}
    r = await control.client.patch(url, json={"streams": ["payments", "journals"]}, headers=org["headers"])
    assert r.json()["api"]["streams"] == ["payments", "journals"]
    same = await control.client.patch(url, json={"streams": ["payments", "journals"]}, headers=org["headers"])
    assert same.status_code == 200

    r = await control.client.patch(
        url, json={"name": "Ledger EU", "credentials": {"api_key": SECRET_2}}, headers=org["headers"]
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Ledger EU" and r.json()["api"]["credential"] is True and not leaked(r.text)
    assert worker.opened[-1][1] == {"api_key": SECRET_2}

    events = (await audit_of(control, org["id"]))[2:]
    assert events == [
        ("source.updated", {"settings": True}),
        ("source.updated", {"streams": 2}),
        ("source.credential_stored", {"kind": "source_auth", "fields": 1, "rotated": True}),
        ("source.updated", {"renamed": True}),
    ]
    assert not leaked(caplog.text) and not leaked(" ".join(str(rec.__dict__) for rec in caplog.records))


async def test_a_change_that_does_not_fit_is_refused_whole(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    url = f"/v1/sources/{src['id']}"
    for patch, errors in (
        ({"settings": {"start_date": "soon"}}, ["/settings/start_date: format"]),
        ({"streams": ["nope"]}, ["/streams/0: not one of the connector's streams"]),
        ({"name": "Other", "credentials": {"api_key": "plain"}}, ["/credentials/api_key: pattern"]),
        (
            {"credentials": {"username": "a", "password": PASSWORD}},
            ["/credentials/api_key: required", "/credentials: only the auth type's fields"],
        ),
    ):
        r = await control.client.patch(url, json=patch, headers=org["headers"])
        assert r.status_code == 422 and r.json()["errors"] == errors, r.text
        assert not leaked(r.text)
    after = (await control.client.get(url, headers=org["headers"])).json()
    assert after["name"] == "Ledger" and after["api"] == src["api"] and len(worker.opened) == 1


async def test_a_credential_not_stored_changes_nothing(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    url = f"/v1/sources/{src['id']}"
    worker.stored = False
    r = await control.client.patch(
        url,
        json={"name": "Renamed", "streams": ["payments"], "credentials": {"api_key": SECRET_2}},
        headers=org["headers"],
    )
    assert r.status_code == 503 and r.json()["type"].endswith("/credential-not-stored")
    after = (await control.client.get(url, headers=org["headers"])).json()
    assert (
        after["name"] == "Ledger" and after["api"]["streams"] == ["invoices"] and after["status"] == "active"
    )


async def test_a_name_in_use_is_refused_before_the_credential_is_sent(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    await connected(control, org, name="First")
    src = await connected(control, org, name="Second")
    r = await control.client.patch(
        f"/v1/sources/{src['id']}",
        json={"name": "first", "credentials": {"api_key": SECRET_2}},
        headers=org["headers"],
    )
    assert r.status_code == 409 and r.json()["type"].endswith("/source-name-taken")
    assert len(worker.opened) == 2


async def test_a_new_credential_mends_a_source_that_needs_one(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    url = f"/v1/sources/{src['id']}"
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(src["id"])).values(status="needs_reauth"))
    assert (await control.client.get(url, headers=org["headers"])).json()["status"] == "needs_reauth"
    for patch in ({"name": "Again"}, {"status": "active"}, {"streams": ["payments"]}):
        r = await control.client.patch(url, json=patch, headers=org["headers"])
        assert r.status_code == 409 and r.json()["type"].endswith("/source-not-editable"), r.text
    r = await control.client.patch(url, json={"credentials": {"api_key": SECRET_2}}, headers=org["headers"])
    assert r.status_code == 200 and r.json()["status"] == "active", r.text
    assert (await audit_of(control, org["id"]))[-2:] == [
        ("source.credential_stored", {"kind": "source_auth", "fields": 1, "rotated": True}),
        ("source.updated", {"status": "active"}),
    ]
    paused = await control.client.patch(url, json={"status": "paused"}, headers=org["headers"])
    assert paused.json()["status"] == "paused"
    r = await control.client.patch(url, json={"credentials": {"api_key": SECRET}}, headers=org["headers"])
    assert r.json()["status"] == "paused"  # a new credential for a paused source leaves it paused


async def test_only_api_sources_have_settings(control: Any, org: dict[str, Any], worker: Worker) -> None:
    async with control.state.db.platform_tx() as s:  # the upload source a first upload makes
        upload = Source(org_id=uuid.UUID(org["id"]), channel="upload", name="File uploads")
        s.add(upload)
        await s.flush()
        path = f"/v1/sources/{upload.id}"
    r = await control.client.patch(
        path, json={"settings": {}, "credentials": {"api_key": SECRET}}, headers=org["headers"]
    )
    assert r.status_code == 422 and r.json()["errors"] == [
        "/settings: only an API or a database source has settings",
        "/credentials: only an API or a database source has credentials",
    ]
    assert (await control.client.get(path, headers=org["headers"])).json()["api"] is None
    assert worker.opened == []


async def test_another_organisations_source_is_not_found(
    control: Any, org: dict[str, Any], worker: Worker
) -> None:
    src = await connected(control, org)
    token, other = await control.signup("Other Ledgers", "IN")
    stranger = control.auth(token, other["id"])
    for patch in ({"credentials": {"api_key": SECRET_2}}, {"settings": {"start_date": "2025-01-01"}}):
        r = await control.client.patch(f"/v1/sources/{src['id']}", json=patch, headers=stranger)
        assert r.status_code == 404, r.text
    assert len(worker.opened) == 1
    assert (await control.client.get(f"/v1/sources/{src['id']}", headers=org["headers"])).json()[
        "api"
    ] == src["api"]
