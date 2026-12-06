"""SFTP drop (P1-T9b, ADR-0037): the organisation's keys and the gateway's protocol, on a real Control DB."""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from sqlalchemy import select, update

from control_api import sftp
from control_api.audit import Actor
from control_api.models import AuditEvent, Org, SftpKey, Source, SyncRun, Upload
from control_api.testing import MAIL_HOOK_SECRET, SFTP_HOOK_SECRET
from dcs_common.ids import workflow_id
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE

pytestmark = pytest.mark.integration

KEY = {"X-DCS-Hook-Key": SFTP_HOOK_SECRET}
MIB = 1024 * 1024


def openssh(private: Any) -> str:
    return (
        private.public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode()
    )


def ed25519_line(comment: str = "asha@laptop") -> str:
    return f"{openssh(ed25519.Ed25519PrivateKey.generate())} {comment}"


def fingerprint(line: str) -> str:
    blob = base64.b64decode(line.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


async def member(control: Any, owner: str, org_id: str, role: str) -> str:
    token, email = await control.user()
    r = await control.client.post(
        f"/v1/orgs/{org_id}/invites", json={"email": email, "role": role}, headers=control.auth(owner, org_id)
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return str(token)


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, created = await control.signup("Drop Box Traders", "IN")
    headers = control.auth(token, created["id"])
    line = ed25519_line()
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Office PC", "public_key": line}, headers=headers
    )
    assert r.status_code == 201, r.text
    return {"token": token, "org": created, "headers": headers, "key": r.json(), "line": line}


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


async def internal(control: Any, route: str, body: dict[str, Any]) -> Any:
    return await control.client.post(f"/internal/sftp/{route}", json=body, headers=KEY)


async def login(control: Any, username: str, fp: str) -> dict[str, Any]:
    r = await internal(control, "login", {"username": username, "fingerprint": fp})
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def open_file(control: Any, key_id: str, filename: str = "march.csv") -> Any:
    return await internal(control, "open", {"key_id": key_id, "filename": filename})


async def upload_row(control: Any, upload_id: str) -> Upload:
    async with control.state.db.platform_tx() as s:
        row = await s.get(Upload, uuid.UUID(upload_id))
    assert row is not None
    return row


async def actions(control: Any, org_id: str) -> list[str]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action).where(AuditEvent.org_id == uuid.UUID(org_id)).order_by(AuditEvent.id)
        )
    return list(rows.scalars())


async def set_org_status(control: Any, org_id: str, status: str) -> None:
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(org_id)).values(status=status))


# ------------------------------------------------------------------------------------- public keys
def test_keys_are_normalised_and_fingerprinted_like_ssh_keygen() -> None:
    line = ed25519_line("someone@example.com")
    parsed = sftp.parse_public_key("  " + line + "\n")
    assert parsed.public_key == " ".join(line.split()[:2])  # the comment (an e-mail address) is dropped
    assert parsed.algorithm == "ssh-ed25519" and parsed.fingerprint == fingerprint(line)
    assert re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", parsed.fingerprint)
    for private in (ec.generate_private_key(ec.SECP256R1()), rsa.generate_private_key(65537, 3072)):
        assert sftp.parse_public_key(openssh(private)).fingerprint == fingerprint(openssh(private))


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("", "Paste one public key line"),
        ("AAAAC3NzaC1lZDI1NTE5AAAAI", "Paste one public key line"),
        ("ssh-dss AAAAB3NzaC1kc3MAAACBAP", "Use an Ed25519, ECDSA or RSA key"),
        ("sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5", "Use an Ed25519, ECDSA or RSA key"),
        ("ssh-ed25519-cert-v01@openssh.com AAAA", "Use an Ed25519, ECDSA or RSA key"),
        ("ssh-ed25519 not*base64", "not a valid public key"),
        ("ssh-ed25519 AAAA", "not a valid public key"),
    ],
)
def test_lines_that_are_not_usable_keys_are_refused(line: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        sftp.parse_public_key(line)


def test_weak_and_mislabelled_keys_are_refused() -> None:
    with pytest.raises(ValueError, match="at least 2048 bits"):
        sftp.parse_public_key(openssh(rsa.generate_private_key(65537, 1024)))  # noqa: S505 - weak on purpose
    rsa_body = openssh(rsa.generate_private_key(65537, 2048)).split()[1]
    with pytest.raises(ValueError, match="not a valid public key"):
        sftp.parse_public_key(f"ssh-ed25519 {rsa_body}")
    p256_body = openssh(ec.generate_private_key(ec.SECP256R1())).split()[1]
    with pytest.raises(ValueError, match="not a valid public key"):
        sftp.parse_public_key(f"ecdsa-sha2-nistp384 {p256_body}")


# ---------------------------------------------------------------------------------- tenant routes
async def test_an_org_registers_a_key_and_reads_its_connection_details(
    control: Any, org: dict[str, Any]
) -> None:
    key = org["key"]
    assert key["name"] == "Office PC" and key["algorithm"] == "ssh-ed25519"
    assert key["fingerprint"] == fingerprint(org["line"]) and key["last_used_at"] is None
    r = await control.client.get("/v1/sftp", headers=org["headers"])
    assert r.status_code == 200
    access = r.json()
    assert (access["host"], access["port"], access["host_key"]) == ("localhost", 2222, None)
    assert access["username"] == org["org"]["slug"] and [k["id"] for k in access["keys"]] == [key["id"]]
    async with control.state.db.platform_tx() as s:
        row = await s.get(SftpKey, uuid.UUID(key["id"]))
        assert row is not None and row.public_key == " ".join(org["line"].split()[:2])
        source = await s.get(Source, row.source_id)
    assert source is not None and (source.channel, source.name) == ("sftp", "SFTP drop")
    assert (await actions(control, org["org"]["id"]))[-2:] == ["source.created", "sftp.key_added"]
    # A second key joins the same source.
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Laptop", "public_key": ed25519_line()}, headers=org["headers"]
    )
    async with control.state.db.platform_tx() as s:
        second = await s.get(SftpKey, uuid.UUID(r.json()["id"]))
    assert second is not None and second.source_id == source.id


async def test_the_panel_sets_what_tenants_are_told(control: Any, org: dict[str, Any], panel: Any) -> None:
    await panel("wheels.sftp_host", "sftp.dcs-pis.example")
    await panel("wheels.sftp_port", 22)
    await panel("wheels.sftp_host_key", "SHA256:" + "A" * 43)
    access = (await control.client.get("/v1/sftp", headers=org["headers"])).json()
    assert (access["host"], access["port"], access["host_key"]) == (
        "sftp.dcs-pis.example",
        22,
        "SHA256:" + "A" * 43,
    )


async def test_duplicate_invalid_and_too_many_keys_are_refused(
    control: Any, org: dict[str, Any], monkeypatch: Any
) -> None:
    headers = org["headers"]
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Again", "public_key": org["line"] + " other-comment"}, headers=headers
    )
    assert r.status_code == 409 and r.json()["type"].endswith("key-exists")
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Bad", "public_key": "ssh-dss AAAAB3NzaC1kc3MAAACBAP"}, headers=headers
    )
    assert r.status_code == 422 and r.json()["type"].endswith("invalid-public-key")
    assert "Ed25519" in r.json()["detail"]
    for body in ({"name": "", "public_key": org["line"]}, {"name": "x" * 81, "public_key": org["line"]}, {}):
        assert (await control.client.post("/v1/sftp/keys", json=body, headers=headers)).status_code == 422
    monkeypatch.setattr(sftp, "MAX_KEYS", 1)
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Two", "public_key": ed25519_line()}, headers=headers
    )
    assert r.status_code == 409 and r.json()["type"].endswith("too-many-keys")


async def test_a_revoked_key_is_gone_and_its_fingerprint_can_return(
    control: Any, org: dict[str, Any]
) -> None:
    headers, key_id = org["headers"], org["key"]["id"]
    assert (await control.client.delete(f"/v1/sftp/keys/{key_id}", headers=headers)).status_code == 204
    assert (await control.client.delete(f"/v1/sftp/keys/{key_id}", headers=headers)).status_code == 404
    assert (await control.client.delete(f"/v1/sftp/keys/{uuid.uuid4()}", headers=headers)).status_code == 404
    assert (await control.client.get("/v1/sftp", headers=headers)).json()["keys"] == []
    assert (await actions(control, org["org"]["id"]))[-1] == "sftp.key_revoked"
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "Back", "public_key": org["line"]}, headers=headers
    )
    assert r.status_code == 201  # unique among active keys only


async def test_roles_and_other_organisations(control: Any, org: dict[str, Any]) -> None:
    org_id = org["org"]["id"]
    viewer = await member(control, org["token"], org_id, "viewer")
    assert (await control.client.get("/v1/sftp", headers=control.auth(viewer, org_id))).status_code == 403
    analyst = await member(control, org["token"], org_id, "analyst")
    ha = control.auth(analyst, org_id)
    assert (
        await control.client.post(
            "/v1/sftp/keys", json={"name": "a", "public_key": ed25519_line()}, headers=ha
        )
    ).status_code == 403
    manager = await member(control, org["token"], org_id, "data_manager")
    hm = control.auth(manager, org_id)
    r = await control.client.post(
        "/v1/sftp/keys", json={"name": "m", "public_key": ed25519_line()}, headers=hm
    )
    assert r.status_code == 201
    # Another organisation cannot see or revoke this one's keys.
    token_b, org_b = await control.signup("Other Drop Ltd", "IN")
    hb = control.auth(token_b, org_b["id"])
    assert (await control.client.delete(f"/v1/sftp/keys/{org['key']['id']}", headers=hb)).status_code == 404
    assert (await control.client.get("/v1/sftp", headers=hb)).json()["keys"] == []


async def test_an_org_that_is_not_active_cannot_add_keys(control: Any, org: dict[str, Any]) -> None:
    await set_org_status(control, org["org"]["id"], "deprovisioning")
    try:
        r = await control.client.post(
            "/v1/sftp/keys", json={"name": "x", "public_key": ed25519_line()}, headers=org["headers"]
        )
        assert r.status_code in (403, 409)
    finally:
        await set_org_status(control, org["org"]["id"], "active")


# ------------------------------------------------------------------------------ the gateway protocol
async def test_login_needs_the_slug_an_active_key_and_an_active_org(
    control: Any, org: dict[str, Any]
) -> None:
    slug, fp, key_id = org["org"]["slug"], org["key"]["fingerprint"], org["key"]["id"]
    assert await login(control, slug, fp) == {"allowed": True, "key_id": key_id}
    assert (await login(control, slug.upper(), fp))["allowed"] is True
    assert await login(control, slug, fingerprint(ed25519_line())) == {"allowed": False, "key_id": None}
    _token_b, org_b = await control.signup("Someone Else Ltd", "IN")
    assert (await login(control, org_b["slug"], fp))["allowed"] is False
    await set_org_status(control, org["org"]["id"], "deprovisioning")
    try:
        assert (await login(control, slug, fp))["allowed"] is False
    finally:
        await set_org_status(control, org["org"]["id"], "active")
    await control.client.delete(f"/v1/sftp/keys/{key_id}", headers=org["headers"])
    assert (await login(control, slug, fp))["allowed"] is False


async def test_a_file_is_opened_received_and_handed_to_ingest(control: Any, org: dict[str, Any]) -> None:
    key_id = org["key"]["id"]
    r = await open_file(control, key_id, "../exports/March sales.csv")
    assert r.status_code == 200, r.text
    opened = r.json()
    assert opened["max_bytes"] == 20480 * MIB
    assert opened["staging_key"].startswith(f"staging/sftp/{opened['upload_id']}-")
    up = await upload_row(control, opened["upload_id"])
    assert (up.channel, up.status, up.filename, up.created_by) == (
        "sftp",
        "uploading",
        "March sales.csv",
        None,
    )
    async with control.state.db.platform_tx() as s:
        key = await s.get(SftpKey, uuid.UUID(key_id))
    assert key is not None and key.last_used_at is not None and up.source_id == key.source_id

    started_before = len(control.state.workflows.started)
    r = await internal(
        control, "received", {"key_id": key_id, "upload_id": opened["upload_id"], "size": 1234}
    )
    assert r.status_code == 200 and r.json() == {"started": True}
    up = await upload_row(control, opened["upload_id"])
    assert up.status == "uploaded" and up.size == 1234 and up.sync_run_id is not None
    async with control.state.db.platform_tx() as s:
        run = await s.get(SyncRun, up.sync_run_id)
        tenant_id = (await s.execute(select(Org.tenant_id).where(Org.id == up.org_id))).scalar_one()
    assert run is not None and run.trigger == "sftp" and run.status == "queued"
    [(workflow, arg, wf_id, queue)] = control.state.workflows.started[started_before:]
    assert (workflow, queue) == (INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE)
    assert wf_id == run.workflow_id == workflow_id("ingest", tenant_id, str(up.id)) and arg.upload_id == str(
        up.id
    )
    assert (await actions(control, org["org"]["id"]))[-2:] == ["file.upload_started", "file.received"]
    # A repeat starts the same workflow ID again (a no-op for Temporal) and changes nothing.
    r = await internal(control, "received", {"key_id": key_id, "upload_id": opened["upload_id"], "size": 1})
    assert r.json() == {"started": True} and (await upload_row(control, opened["upload_id"])).size == 1234


async def test_a_rename_names_the_file_when_it_is_handed_over(control: Any, org: dict[str, Any]) -> None:
    key_id = org["key"]["id"]
    opened = (await open_file(control, key_id, "april.csv.filepart")).json()
    r = await internal(
        control,
        "received",
        {"key_id": key_id, "upload_id": opened["upload_id"], "size": 9, "filename": "april.csv"},
    )
    assert r.status_code == 200
    assert (await upload_row(control, opened["upload_id"])).filename == "april.csv"
    r = await internal(
        control,
        "received",
        {"key_id": key_id, "upload_id": opened["upload_id"], "size": 9, "filename": " .. "},
    )
    assert r.status_code == 400 and r.json()["type"].endswith("invalid-filename")


async def test_open_refusals(control: Any, org: dict[str, Any], panel: Any) -> None:
    key_id, org_id = org["key"]["id"], org["org"]["id"]
    r = await open_file(control, key_id, " .. ")
    assert r.status_code == 400 and r.json()["type"].endswith("invalid-filename")
    r = await open_file(control, str(uuid.uuid4()))
    assert r.status_code == 409 and r.json()["type"].endswith("key-revoked")
    await panel("wheels.max_concurrent_uploads", 1)
    first = (await open_file(control, key_id)).json()
    r = await open_file(control, key_id)
    assert r.status_code == 429 and r.json()["type"].endswith("too-many-uploads")
    await internal(control, "received", {"key_id": key_id, "upload_id": first["upload_id"], "size": 1})
    await panel("wheels.sftp_files_per_hour", 2)
    second = await open_file(control, key_id)
    assert second.status_code == 200
    await internal(
        control, "cancel", {"key_id": key_id, "upload_id": second.json()["upload_id"], "reason": "cancelled"}
    )
    r = await open_file(control, key_id)
    assert r.status_code == 429 and r.json()["type"].endswith("too-many-files")
    await set_org_status(control, org_id, "deprovisioning")
    try:
        r = await open_file(control, key_id)
        assert r.status_code == 409 and r.json()["type"].endswith("org-not-active")
    finally:
        await set_org_status(control, org_id, "active")
    async with control.state.db.platform_tx() as s:
        key = await s.get(SftpKey, uuid.UUID(key_id))
        assert key is not None
        await s.execute(update(Source).where(Source.id == key.source_id).values(status="paused"))
    r = await open_file(control, key_id)
    assert r.status_code == 409 and r.json()["type"].endswith("source-not-active")
    await control.client.delete(f"/v1/sftp/keys/{key_id}", headers=org["headers"])
    r = await open_file(control, key_id)
    assert r.status_code == 409 and r.json()["type"].endswith("key-revoked")


async def test_a_key_revoked_mid_transfer_fails_the_file(control: Any, org: dict[str, Any]) -> None:
    key_id = org["key"]["id"]
    opened = (await open_file(control, key_id)).json()
    await control.client.delete(f"/v1/sftp/keys/{key_id}", headers=org["headers"])
    started = len(control.state.workflows.started)
    r = await internal(control, "received", {"key_id": key_id, "upload_id": opened["upload_id"], "size": 5})
    assert r.status_code == 409 and r.json()["type"].endswith("key-revoked")
    up = await upload_row(control, opened["upload_id"])
    assert up.status == "failed" and up.error == {"code": "key-revoked"}
    assert len(control.state.workflows.started) == started


async def test_cancel_records_why_a_file_did_not_come(control: Any, org: dict[str, Any]) -> None:
    key_id = org["key"]["id"]
    removed = (await open_file(control, key_id, "a.filepart")).json()["upload_id"]
    dropped = (await open_file(control, key_id, "b.csv")).json()["upload_id"]
    for upload_id, reason in ((removed, "cancelled"), (dropped, "transfer-interrupted")):
        r = await internal(control, "cancel", {"key_id": key_id, "upload_id": upload_id, "reason": reason})
        assert r.status_code == 204
    assert (await upload_row(control, removed)).status == "cancelled"
    failed = await upload_row(control, dropped)
    assert failed.status == "failed" and failed.error == {"code": "transfer-interrupted"}
    # Only an upload still being written changes.
    r = await internal(control, "cancel", {"key_id": key_id, "upload_id": dropped, "reason": "cancelled"})
    assert r.status_code == 204 and (await upload_row(control, dropped)).status == "failed"
    log = await actions(control, org["org"]["id"])
    assert log[-2:] == ["file.upload_cancelled", "file.rejected"]


async def test_the_gateway_only_reaches_sftp_uploads_of_the_keys_org(
    control: Any, org: dict[str, Any]
) -> None:
    key_id = org["key"]["id"]
    opened = (await open_file(control, key_id)).json()
    token_b, org_b = await control.signup("Elsewhere Ltd", "IN")
    hb = control.auth(token_b, org_b["id"])
    other_key = (
        await control.client.post(
            "/v1/sftp/keys", json={"name": "b", "public_key": ed25519_line()}, headers=hb
        )
    ).json()["id"]
    ticket = await control.client.post(
        "/v1/uploads", json={"filename": "a.csv", "size": 5}, headers=org["headers"]
    )
    for body in (
        {"key_id": other_key, "upload_id": opened["upload_id"], "size": 1},  # another org's key
        {"key_id": key_id, "upload_id": ticket.json()["upload"]["id"], "size": 1},  # a browser upload
    ):
        assert (await internal(control, "received", body)).status_code == 404
        cancel = {"key_id": body["key_id"], "upload_id": body["upload_id"], "reason": "cancelled"}
        assert (await internal(control, "cancel", cancel)).status_code == 404
    assert (await upload_row(control, opened["upload_id"])).status == "uploading"


async def test_internal_routes_need_their_own_key_and_a_valid_body(control: Any, org: dict[str, Any]) -> None:
    body = {"username": org["org"]["slug"], "fingerprint": org["key"]["fingerprint"]}
    for headers in ({}, {"X-DCS-Hook-Key": MAIL_HOOK_SECRET}, {"X-DCS-Hook-Key": SFTP_HOOK_SECRET + "x"}):
        for route in ("login", "open", "received", "cancel"):
            r = await control.client.post(f"/internal/sftp/{route}", json=body, headers=headers)
            assert r.status_code == 404, route
    for bad in (
        ("login", {"username": "x", "fingerprint": "MD5:aa"}),
        ("login", body | {"extra": 1}),
        ("open", {"key_id": org["key"]["id"], "filename": ""}),
        ("received", {"key_id": org["key"]["id"], "upload_id": str(uuid.uuid4()), "size": -1}),
        ("cancel", {"key_id": org["key"]["id"], "upload_id": str(uuid.uuid4()), "reason": "because"}),
    ):
        r = await internal(control, bad[0], bad[1])
        assert r.status_code == 400 and r.json()["type"].endswith("invalid-sftp-request"), bad
