"""``acquire.store_credential`` (P4-T5a, ADR-0118) on a real Control DB, as ``dcs_control_acquire``: behind
control-api's ``POST /v1/sources`` and ``PATCH``, the credential the route sends is sealed with the tenant's key under
the source's purpose, as the sync opens it, and a new one replaces it; every box that is not for this worker, this
source or this auth type is refused in words that name no value. And ``acquire.make_key_pair`` (P5-T1f, ADR-0174): the
pair made here, its private half sealed the same way, its public half on the source."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
    load_ssh_private_key,
    load_ssh_public_key,
)
from pydantic import SecretStr
from sqlalchemy import select, update
from temporalio.exceptions import ApplicationError

from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import SYNC_REFUSED
from acquire_worker.credentials import CredentialActivities, key_pair, transit_key
from acquire_worker.testing import SHOP_KEY, Shop
from acquire_worker.worker import record_versions
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import Credential, Org, Source, TenantKey
from control_api.state import WorkflowUnavailableError
from control_api.testing import TRANSIT_PUBLIC
from dcs_connector_postgres import Postgres
from dcs_connector_snowflake import Snowflake
from dcs_contracts.connector_spec import CREDENTIAL_HOSTS
from dcs_contracts.workflows import (
    MAKE_KEY_PAIR_WORKFLOW,
    STORE_CREDENTIAL_WORKFLOW,
    MakeKeyPairInput,
    MakeKeyPairResult,
    StoreCredentialInput,
    StoreCredentialResult,
)
from dcs_vault import Sealed, Vault, build_aad
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault.transit import load_public, new_key_pair, seal_to

pytestmark = pytest.mark.integration

ROTATED = "cassette-key-2"


def body(**over: Any) -> dict[str, Any]:
    return {
        "channel": "api",
        "connector": "shop",
        "name": "Shop",
        "auth_type": "api_key",
        "settings": {"start_date": "2026-01-01"},
        "credentials": {"api_key": SHOP_KEY},
    } | over


@pytest.fixture
async def worker(control: Any, cluster: Any) -> AsyncIterator[CredentialActivities]:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    registry = ConnectorRegistry({"shop": Shop}, {"postgres": Postgres, "snowflake": Snowflake})
    await record_versions(
        db, registry
    )  # what the worker does when it starts: control-api reads the spec there
    acts = CredentialActivities(
        settings, db, Vault(build_key_service(settings)), registry, transit_key(settings)
    )

    async def run(inp: StoreCredentialInput) -> StoreCredentialResult:  # as StoreCredentialWorkflow answers
        try:
            return await acts.store_credential(inp)
        except ApplicationError as exc:
            raise WorkflowUnavailableError(STORE_CREDENTIAL_WORKFLOW) from exc

    async def make(inp: MakeKeyPairInput) -> MakeKeyPairResult:
        try:
            return await acts.make_key_pair(inp)
        except ApplicationError as exc:
            raise WorkflowUnavailableError(MAKE_KEY_PAIR_WORKFLOW) from exc

    handlers = control.state.workflows.handlers
    handlers |= {STORE_CREDENTIAL_WORKFLOW: run, MAKE_KEY_PAIR_WORKFLOW: make}
    yield acts
    for name in (STORE_CREDENTIAL_WORKFLOW, MAKE_KEY_PAIR_WORKFLOW):
        handlers.pop(name, None)
    await db.dispose()


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Credential Traders", "IN")
    return {"org": o, "id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


async def opened(
    control: Any, org: dict[str, Any], source_id: str, kind: str = "source_auth"
) -> tuple[dict[str, str], Credential]:
    """The source's credential of ``kind`` as the sync opens it (``acquire.extract``)."""
    async with control.state.db.platform_tx() as s:
        [cred] = (
            await s.scalars(
                select(Credential).where(
                    Credential.source_id == uuid.UUID(source_id), Credential.kind == kind
                )
            )
        ).all()
        key = await s.get(TenantKey, uuid.UUID(org["id"]))
    assert key is not None
    tkey = VaultTenantKey(org["tenant"], key.kms_key_arn, bytes(key.wrapped_dek))
    vault = Vault(build_key_service(control.settings))
    plain = await vault.open(tkey, Sealed(bytes(cred.ciphertext), bytes(cred.nonce), cred.aad))
    return json.loads(plain), cred


async def test_the_route_s_credential_is_sealed_with_the_tenant_key(
    control: Any, org: dict[str, Any], worker: CredentialActivities
) -> None:
    r = await control.client.post("/v1/sources", json=body(), headers=org["headers"])
    assert r.status_code == 201, r.text
    src = r.json()
    fields, cred = await opened(control, org, src["id"])
    assert fields == {"api_key": SHOP_KEY} and cred.kind == "source_auth" and cred.rotated_at is None
    assert (
        cred.aad == build_aad(org["tenant"], "source_auth", src["id"])
        and SHOP_KEY.encode() not in cred.ciphertext
    )

    r = await control.client.patch(
        f"/v1/sources/{src['id']}", json={"credentials": {"api_key": ROTATED}}, headers=org["headers"]
    )
    assert r.status_code == 200, r.text
    fields, again = await opened(control, org, src["id"])
    assert fields == {"api_key": ROTATED} and again.id == cred.id and again.rotated_at is not None
    assert r.json()["api"]["credential_updated_at"] is not None


async def test_a_password_is_sealed_with_the_host_it_is_for(
    control: Any, org: dict[str, Any], worker: CredentialActivities
) -> None:
    """ADR-0166: a new host comes with the credential typed again, and is sealed with it."""
    login = {"user": "dcs_reader", "password": "pw-ReadOnly-90210"}
    database = {
        "channel": "database",
        "connector": "postgres",
        "name": "Shop database",
        "auth_type": "basic",
        "settings": {"host": "DB.shop.example", "port": 5432, "database": "shop"},
        "credentials": login,
    }
    r = await control.client.post("/v1/sources", json=database, headers=org["headers"])
    assert r.status_code == 201, r.text
    src = r.json()["id"]
    fields, _ = await opened(control, org, src)
    assert fields == login | {CREDENTIAL_HOSTS: '{"host": "db.shop.example"}'}
    moved = {"settings": database["settings"] | {"host": "db.other.example"}, "credentials": login}  # type: ignore[operator]
    r = await control.client.patch(f"/v1/sources/{src}", json=moved, headers=org["headers"])
    assert r.status_code == 200, r.text
    fields, _ = await opened(control, org, src)
    assert fields == login | {CREDENTIAL_HOSTS: '{"host": "db.other.example"}'}

    await refused(worker, box_for(org, src, login), "which host it is for")
    shop = await connected(control, org)  # its vendor's address is the only one
    await refused(
        worker, box_for(org, shop, {"api_key": "secret-value", CREDENTIAL_HOSTS: "{}"}), "which host"
    )


async def test_a_refusal_withdraws_the_new_source(
    control: Any, org: dict[str, Any], worker: CredentialActivities, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "transit", None)  # a worker deployed without its key
    r = await control.client.post("/v1/sources", json=body(), headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("/credential-not-stored")
    listed = (
        await control.client.get("/v1/sources", params={"channel": "api"}, headers=org["headers"])
    ).json()
    assert listed == []


async def test_a_webhook_secret_is_shown_once_and_sealed_for_the_sync(
    control: Any, org: dict[str, Any], worker: CredentialActivities
) -> None:
    """P4-T6c, ADR-0127: control-api makes the secret, the worker seals it as the source's ``webhook_secret`` beside
    its sign-in, and a new one replaces it; the source shows its hook URL, never the secret."""
    src = await connected(control, org)
    r = await control.client.post(f"/v1/sources/{src}/webhook-secret", headers=org["headers"])
    assert r.status_code == 201, r.text
    made = r.json()
    assert made["url"] == f"{control.settings.webhook_base_url}/v1/hooks/shop/{org['id']}/{src}"
    assert made["header"] == "X-Shop-Signature" and len(made["secret"]) >= 32
    fields, cred = await opened(control, org, src, "webhook_secret")
    assert fields == {"secret": made["secret"]} and cred.aad == build_aad(
        org["tenant"], "webhook_secret", src
    )
    assert (await opened(control, org, src))[0] == {"api_key": SHOP_KEY}  # the sign-in stands

    shown = await control.client.get(f"/v1/sources/{src}", headers=org["headers"])
    assert shown.json()["api"]["webhook"]["url"] == made["url"] and made["secret"] not in shown.text
    assert shown.json()["api"]["credential"] is True

    again = (await control.client.post(f"/v1/sources/{src}/webhook-secret", headers=org["headers"])).json()
    fields, replaced = await opened(control, org, src, "webhook_secret")
    assert again["secret"] != made["secret"] and fields == {"secret": again["secret"]}
    assert replaced.id == cred.id and replaced.rotated_at is not None


async def test_a_webhook_secret_box_holds_its_one_field_only(
    control: Any, org: dict[str, Any], worker: CredentialActivities
) -> None:
    src = await connected(control, org)

    def secret_box(fields: Any) -> StoreCredentialInput:
        aad = build_aad(org["tenant"], "webhook_secret", src)
        box = seal_to(load_public(TRANSIT_PUBLIC), json.dumps(fields).encode(), aad).to_text()
        return StoreCredentialInput(org["id"], org["tenant"], src, "webhook_secret", box)

    await refused(worker, secret_box({"secret": "w" * 40, "api_key": "x"}), "do not fit")
    await refused(worker, secret_box({"secret": "short"}), "do not fit")
    stored = await worker.store_credential(secret_box({"secret": "w" * 40}))
    assert stored.stored and stored.fields == 1


# --------------------------------------------------------------------------------- a key pair made here (ADR-0174)
def warehouse(**over: Any) -> dict[str, Any]:
    return {
        "channel": "database",
        "connector": "snowflake",
        "name": f"Warehouse {uuid.uuid4().hex[:6]}",
        "auth_type": "generated_key_pair",
        "settings": {"account": "acme-shop01", "database": "ANALYTICS", "user": "DCS_READER"},
    } | over


def public_half(private: str) -> str:
    key = load_pem_private_key(private.encode(), None)
    assert isinstance(key, rsa.RSAPrivateKey) and key.key_size == 2048
    spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(spki).decode()


async def test_a_source_s_key_is_made_here_and_only_its_public_half_is_shown(
    control: Any, org: dict[str, Any], worker: CredentialActivities, caplog: pytest.LogCaptureFixture
) -> None:
    r = await control.client.post("/v1/sources", json=warehouse(), headers=org["headers"])
    assert r.status_code == 201, r.text
    src, shown = r.json()["id"], r.json()["database"]
    fields, cred = await opened(control, org, src)
    assert (
        set(fields) == {"private_key"} and cred.rotated_at is None
    )  # Snowflake is at its own address: no host
    assert shown["public_key"] == public_half(fields["private_key"]) and shown["credential"] is True
    assert cred.aad == build_aad(org["tenant"], "source_auth", src)
    assert "PRIVATE KEY" not in r.text and fields["private_key"].splitlines()[3] not in caplog.text

    again = await control.client.post(f"/v1/sources/{src}/key-pair", headers=org["headers"])
    assert again.status_code == 200, again.text
    newer, replaced = await opened(control, org, src)
    assert newer != fields and replaced.id == cred.id and replaced.rotated_at is not None
    assert again.json()["database"]["public_key"] == public_half(newer["private_key"]) != shown["public_key"]
    assert "PRIVATE KEY" not in again.text

    # a pair the worker made whose answer never came back: DCS no longer says the old public half is the one
    await worker.make_key_pair(MakeKeyPairInput(org["id"], org["tenant"], src))
    r = await control.client.get(f"/v1/sources/{src}", headers=org["headers"])
    assert r.json()["database"]["public_key"] is None and r.json()["database"]["credential"] is True


async def test_a_key_pair_is_made_only_for_a_source_that_signs_in_with_one(
    control: Any, org: dict[str, Any], worker: CredentialActivities, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_pair(source_id: str, match: str, of: dict[str, Any] = org) -> None:
        with pytest.raises(ApplicationError, match=match) as err:
            await worker.make_key_pair(MakeKeyPairInput(of["id"], of["tenant"], source_id))
        assert err.value.type == SYNC_REFUSED and err.value.non_retryable

    shop = await connected(control, org)
    await no_pair(shop, "a key pair of its own")
    assert (await opened(control, org, shop))[0] == {"api_key": SHOP_KEY}
    src = (await control.client.post("/v1/sources", json=warehouse(), headers=org["headers"])).json()["id"]
    before = await opened(control, org, src)
    await refused(worker, box_for(org, src, {"private_key": "secret-value"}), "do not fit the auth type")
    _, other = await control.signup("Other Key Co", "IN")
    await no_pair(src, "not this organisation's", {"id": other["id"], "tenant": other["tenant_id"]})
    await no_pair(src, "do not match", org | {"tenant": other["tenant_id"]})
    await set_source(control, src, config={"auth_type": "basic", "settings": {}})
    await no_pair(src, "a key pair of its own")
    await set_source(control, src, status="deleted")
    await no_pair(src, "this worker syncs")
    monkeypatch.setattr(worker, "connectors", ConnectorRegistry({}))
    await no_pair(shop, "connector is not shipped")
    assert (await opened(control, org, src))[0] == before[0]


async def test_dcs_key_to_an_ssh_server_is_a_credential_of_its_own(
    control: Any, org: dict[str, Any], worker: CredentialActivities
) -> None:
    """ADR-0175: beside the database's sign-in, for no host: signing in with a key tells the server nothing to use."""
    sent = {
        "channel": "database",
        "connector": "postgres",
        "name": f"Back office {uuid.uuid4().hex[:6]}",
        "auth_type": "basic",
        "settings": {"host": "db.shop.internal", "port": 5432, "database": "shop"},
        "ssh": {"mode": "tunnel", "host": "ssh.shop.example", "user": "dcs"},
        "credentials": {"user": "dcs_reader", "password": "pw-ReadOnly-1"},
    }
    r = await control.client.post("/v1/sources", json=sent, headers=org["headers"])
    assert r.status_code == 201, r.text
    src, shown = r.json()["id"], r.json()["database"]["ssh"]
    key, cred = await opened(control, org, src, "ssh_key")
    assert set(key) == {"private_key"} and cred.aad == build_aad(org["tenant"], "ssh_key", src)
    private = load_ssh_private_key(key["private_key"].encode(), None)
    assert load_ssh_public_key(shown["public_key"].encode()) == private.public_key()
    assert "PRIVATE KEY" not in r.text
    fields, _ = await opened(control, org, src)
    assert fields["password"] == "pw-ReadOnly-1"
    assert json.loads(fields[CREDENTIAL_HOSTS]) == {"@ssh": "ssh.shop.example", "host": "db.shop.internal"}
    # only the worker makes one: a box of control-api's is not taken for it
    aad = build_aad(org["tenant"], "ssh_key", src)
    box = seal_to(load_public(TRANSIT_PUBLIC), json.dumps({"private_key": "mine"}).encode(), aad).to_text()
    await refused(
        worker, StoreCredentialInput(org["id"], org["tenant"], src, "ssh_key", box), "does not store"
    )
    # nor is one made for a source no SSH server leads to
    house = (await control.client.post("/v1/sources", json=warehouse(), headers=org["headers"])).json()["id"]
    with pytest.raises(ApplicationError, match="not reached through an SSH server"):
        await worker.make_key_pair(MakeKeyPairInput(org["id"], org["tenant"], house, "ssh_key"))


def test_the_public_half_is_in_the_form_its_server_takes() -> None:
    private, public = key_pair("rsa_2048")
    assert public == public_half(private) and "\n" not in public
    private, public = key_pair("ed25519")  # an SSH server's, one line of its authorized_keys
    key = load_ssh_private_key(private.encode(), None)
    assert public.startswith("ssh-ed25519 ") and "\n" not in public
    assert load_ssh_public_key(public.encode()) == key.public_key()


# ------------------------------------------------------------------------------------------------ refusals
async def connected(control: Any, org: dict[str, Any]) -> str:
    r = await control.client.post(
        "/v1/sources", json=body(name=f"Shop {uuid.uuid4().hex[:6]}"), headers=org["headers"]
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def box_for(
    org: dict[str, Any],
    source_id: str,
    fields: Any,
    *,
    aad_source: str | None = None,
    public: str = TRANSIT_PUBLIC,
) -> StoreCredentialInput:
    aad = build_aad(org["tenant"], "source_auth", aad_source or source_id)
    plain = fields if isinstance(fields, bytes) else json.dumps(fields).encode()
    box = seal_to(load_public(public), plain, aad).to_text()
    return StoreCredentialInput(org["id"], org["tenant"], source_id, "source_auth", box)


async def refused(worker: CredentialActivities, inp: StoreCredentialInput, match: str) -> None:
    with pytest.raises(ApplicationError, match=match) as err:
        await worker.store_credential(inp)
    assert err.value.type == SYNC_REFUSED and err.value.non_retryable
    assert "sk_" not in str(err.value) and "secret-value" not in str(err.value)


async def set_source(control: Any, source_id: str, **values: Any) -> None:
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(source_id)).values(**values))


async def test_boxes_not_for_this_worker_or_source_are_refused(
    control: Any, org: dict[str, Any], worker: CredentialActivities, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = await connected(control, org)
    good = {"api_key": "secret-value"}
    await refused(worker, box_for(org, src, good, aad_source=str(uuid.uuid4())), "not sealed to this worker")
    await refused(worker, box_for(org, src, good, public=new_key_pair()[1]), "not sealed to this worker")
    await refused(worker, replace(box_for(org, src, good), box="not-a-box"), "not sealed to this worker")
    await refused(worker, box_for(org, src, b"[1]"), "not an object of text fields")
    await refused(worker, box_for(org, src, b"{nope"), "not a JSON object")
    await refused(
        worker, box_for(org, src, {"api_key": "secret-value", "x": "sk_1"}), "do not fit the auth type"
    )
    await refused(
        worker, replace(box_for(org, src, good), kind="oauth_token"), "kind this route does not store"
    )
    await refused(worker, replace(box_for(org, src, good), tenant_id="t_other"), "do not match")
    await refused(worker, box_for(org, str(uuid.uuid4()), good), "not this organisation's")

    _, other = await control.signup("Other Credential Co", "IN")
    stranger = {"id": other["id"], "tenant": other["tenant_id"]}
    await refused(
        worker, box_for(stranger, src, good), "not this organisation's"
    )  # RLS: B never reads A's source

    monkeypatch.setattr(worker, "connectors", ConnectorRegistry({}))
    await refused(worker, box_for(org, src, good), "connector is not shipped")
    monkeypatch.undo()
    await set_source(control, src, config={"auth_type": "oauth2", "settings": {}, "streams": []})
    await refused(worker, box_for(org, src, good), "not of the source's auth type")
    await set_source(control, src, config={"settings": {}})
    await refused(worker, box_for(org, src, good), "no auth type")
    await set_source(control, src, status="deleted")
    await refused(worker, box_for(org, src, good), "this worker syncs")
    async with control.state.db.platform_tx() as s:  # the upload source a first upload makes
        upload = Source(org_id=uuid.UUID(org["id"]), channel="upload", name="File uploads")
        s.add(upload)
        await s.flush()
        upload_id = str(upload.id)
    await refused(worker, box_for(org, upload_id, good), "this worker syncs")
    monkeypatch.setattr(worker, "transit", None)
    await refused(worker, box_for(org, src, good), "no transit key")

    fields, _ = await opened(control, org, src)
    assert fields == {"api_key": SHOP_KEY}, "a refused box replaced the credential"


async def test_an_organisation_being_removed_stores_nothing(
    control: Any, org: dict[str, Any], worker: CredentialActivities
) -> None:
    src = await connected(control, org)
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(org["id"])).values(status="deprovisioning"))
    await refused(worker, box_for(org, src, {"api_key": "secret-value"}), "not active")
