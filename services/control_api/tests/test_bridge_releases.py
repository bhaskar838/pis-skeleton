"""Releases of the Bridge Agent (P5-T4c, ADR-0169) on a real Control DB: staff take only what DCS signed, once per
version; its rollout begins at no one, moves by a person's decision and is audited; a withdrawn release never comes
back; owners download the installers of the newest release offered to everyone (P5-T6a, ADR-0181); and what the relay
says of updates reaches the organisation's audit log."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from typing import Any

import asyncpg
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import delete, select

from control_api import bridge
from control_api.mailer import MemoryMailer
from control_api.models import AuditEvent, BridgeEvent, BridgeRelease
from control_api.realtime import MemoryPublisher
from control_api.testing import seed_agent, signed_release

pytestmark = pytest.mark.integration

RELEASES = "/v1/admin/bridge/releases"


def staff(control: Any, role: str = "staff_ops") -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-m06", [role], mfa=True))
    return headers


@pytest.fixture(autouse=True)
async def no_releases(control: Any, cluster: Any) -> None:
    """The table is the platform's: every test begins with none."""
    owner = await asyncpg.connect(
        cluster.control("dcs_control_owner").replace("postgresql+asyncpg", "postgresql")
    )
    async with owner.transaction():
        await owner.execute("SELECT set_config('app.scope', 'platform', true)")
        await owner.execute("DELETE FROM bridge_release")
    await owner.close()


async def take(control: Any, body: dict[str, Any], role: str = "staff_ops") -> Any:
    return await control.client.post(RELEASES, json=body, headers=staff(control, role))


async def change(control: Any, version: str, **values: Any) -> Any:
    return await control.client.patch(f"{RELEASES}/{version}", json=values, headers=staff(control))


async def audited(control: Any, version: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        events = await s.scalars(
            select(AuditEvent)
            .where(AuditEvent.target_type == "bridge_release", AuditEvent.target_id == version)
            .order_by(AuditEvent.id)
        )
        return [(e.action, e.details) for e in events]


async def test_a_signed_release_is_taken_once_and_offered_to_no_one(control: Any) -> None:
    version = f"2.0.{uuid.uuid4().int % 10000}"
    body = signed_release(version)
    taken = await take(control, body)
    assert taken.status_code == 201, taken.text
    release = taken.json()
    assert (release["version"], release["replaces_from"], release["key_id"]) == (version, "1.0.0", "test")
    assert (release["status"], release["rollout_percent"], release["created"]) == ("active", 0, True)
    assert release["released_at"] == "2026-12-24T10:00:00Z"
    assert [(f["os"], f["architecture"], f["size_bytes"]) for f in release["files"]] == [
        ("windows", "amd64", 12 << 20),
        ("linux", "amd64", 12 << 20),
    ]
    assert release["files"][0]["sha256"] == hashlib.sha256(f"{version} windows amd64".encode()).hexdigest()

    again = await take(control, body)
    assert again.status_code == 200
    assert again.json() == {**release, "created": False}
    other = await take(control, signed_release(version, replaces_from="1.5.0"))
    assert (other.status_code, other.json()["type"].rsplit("/", 1)[-1]) == (409, "release-exists")
    ((action, details),) = await audited(control, version)
    assert action == "bridge.release_imported"
    assert details == {
        "manifest_sha256": hashlib.sha256(base64.b64decode(body["manifest"])).hexdigest(),
        "key_id": "test",
        "files": 2,
    }


async def test_only_what_dcs_signed_is_taken(control: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    good = signed_release("3.0.0")
    forged = signed_release("3.0.0", key=ec.generate_private_key(ec.SECP256R1()))
    refused = {
        "another key": forged,
        "a key it has not": {**good, "key_id": "next"},
        "another manifest": {**good, "manifest": signed_release("3.0.1")["manifest"]},
        "no signature": {**good, "signature": base64.b64encode(b"x" * 70).decode()},
    }
    for why, body in refused.items():
        answer = await take(control, body)
        assert (answer.status_code, answer.json()["type"].rsplit("/", 1)[-1]) == (
            422,
            "release-not-signed",
        ), why
    # signed, but no agent would take it: not later than what it replaces
    answer = await take(control, signed_release("3.0.0", replaces_from="3.0.0"))
    assert (answer.status_code, answer.json()["type"].rsplit("/", 1)[-1]) == (422, "release-not-valid")
    for bad in ({**good, "manifest": "***"}, {**good, "manifest": ""}, {**good, "extra": 1}):
        assert (await take(control, bad)).status_code == 422
    monkeypatch.setattr(control.state.settings, "bridge_update_keys", "")
    answer = await take(control, good)
    assert (answer.status_code, answer.json()["type"].rsplit("/", 1)[-1]) == (
        503,
        "bridge-releases-unavailable",
    )
    async with control.state.db.platform_tx() as s:
        assert (await s.scalars(select(BridgeRelease))).all() == []


async def test_a_rollout_moves_by_a_persons_decision_and_ends_for_good(
    control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = f"4.0.{uuid.uuid4().int % 10000}"
    assert (await take(control, signed_release(version))).status_code == 201
    first = (await change(control, version, rollout_percent=5)).json()
    assert (first["status"], first["rollout_percent"]) == ("active", 5)
    same = await change(control, version, rollout_percent=5, status="active")
    assert same.json() == first  # nothing changed: nothing is written
    assert (await change(control, version, status="paused")).json()["rollout_percent"] == 5
    assert (await change(control, version, status="active", rollout_percent=50)).status_code == 200

    # a key the deployment gave up: what it signed is rolled out no further, and can still be stopped
    monkeypatch.setattr(control.state.settings, "bridge_update_keys", control_keys_without_test())
    gone = await change(control, version, rollout_percent=100)
    assert (gone.status_code, gone.json()["type"].rsplit("/", 1)[-1]) == (409, "release-key-gone")
    assert (await change(control, version, status="paused")).status_code == 200
    monkeypatch.undo()

    assert (await change(control, version, status="withdrawn")).json()["status"] == "withdrawn"
    back = await change(control, version, status="active")
    assert (back.status_code, back.json()["type"].rsplit("/", 1)[-1]) == (409, "release-withdrawn")
    assert [
        details for action, details in await audited(control, version) if action == "bridge.release_changed"
    ] == [
        {"rollout_percent": {"from": 0, "to": 5}},
        {"status": {"from": "active", "to": "paused"}},
        {"status": {"from": "paused", "to": "active"}, "rollout_percent": {"from": 5, "to": 50}},
        {"status": {"from": "active", "to": "paused"}},
        {"status": {"from": "paused", "to": "withdrawn"}},
    ]
    assert (await change(control, version)).status_code == 422
    assert (await change(control, version, rollout_percent=101)).status_code == 422
    assert (await change(control, "9.9.9", rollout_percent=1)).status_code == 404
    assert (await change(control, "latest", rollout_percent=1)).status_code == 422


async def test_owners_download_the_newest_release_offered_to_everyone(
    control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, org = await control.signup(f"Installs {uuid.uuid4().hex[:6]}", "IN")
    owner = control.auth(token, org["id"])

    async def offered() -> Any:
        answer = await control.client.get("/v1/bridge/installers", headers=owner)
        assert answer.status_code == 200, answer.text
        return answer.json()

    nothing = {"version": None, "released_at": None, "files": []}
    assert await offered() == nothing
    taken = await take(control, signed_release("6.9.0", installers=("msi", "deb", "rpm")))
    assert taken.status_code == 201, taken.text
    assert [(i["name"], i["kind"], i["os"]) for i in taken.json()["installers"]] == [
        ("DCS-Bridge-6.9.0-x64.msi", "msi", "windows"),
        ("DCS-Bridge-6.9.0-x64.deb", "deb", "linux"),
        ("DCS-Bridge-6.9.0-x64.rpm", "rpm", "linux"),
    ]
    await change(control, "6.9.0", rollout_percent=99)
    assert await offered() == nothing  # still being tried: a new computer does not begin with it
    await change(control, "6.9.0", rollout_percent=100)
    first = await offered()
    assert (first["version"], first["released_at"]) == ("6.9.0", "2026-12-24T10:00:00Z")
    msi = first["files"][0]
    sha256 = hashlib.sha256(b"DCS-Bridge-6.9.0-x64.msi").hexdigest()
    assert msi == {
        "name": "DCS-Bridge-6.9.0-x64.msi",
        "kind": "msi",
        "os": "windows",
        "architecture": "amd64",
        "size_bytes": 14 << 20,
        "sha256": sha256,
        "url": f"https://downloads.dcs-pis.app/bridge/{sha256}/DCS-Bridge-6.9.0-x64.msi",
    }

    # a newer one (6.10 comes after 6.9), one without installers, and one that is stopped
    for version, kinds in (("6.10.0", ("msi",)), ("6.11.0", ()), ("6.12.0", ("msi",))):
        assert (await take(control, signed_release(version, installers=kinds))).status_code == 201
        assert (await change(control, version, rollout_percent=100)).status_code == 200
    assert (await change(control, "6.12.0", status="paused")).status_code == 200
    assert [f["name"] for f in (await offered())["files"]] == ["DCS-Bridge-6.10.0-x64.msi"]
    await change(control, "6.10.0", status="withdrawn")
    assert await offered() == first

    get = control.state.config.get_str

    async def elsewhere(key: str) -> Any:
        return "https://dl.example.com/" if key == "wheels.bridge_downloads_url" else await get(key)

    monkeypatch.setattr(control.state.config, "get_str", elsewhere)
    assert (await offered())["files"][0]["url"] == f"https://dl.example.com/{sha256}/{msi['name']}"
    assert (await control.client.get("/v1/bridge/installers")).status_code == 401


def control_keys_without_test() -> str:
    from control_api.cosign_testing import public_der

    return f"next={public_der(ec.generate_private_key(ec.SECP256R1()))}"


async def test_staff_see_how_far_a_release_got_and_nobody_else(control: Any, cluster: Any) -> None:
    patch = uuid.uuid4().int % 10000
    old, new = f"5.0.{patch}", f"5.1.{patch}"
    for version in (old, new):
        assert (await take(control, signed_release(version))).status_code == 201
    token, org = await control.signup(f"Updates {uuid.uuid4().hex[:6]}", "IN")
    for running, stands in (
        (new, (new, "installed")),
        (old, (new, "waiting")),
        (old, (new, "waiting")),
        (old, (new, "rolled_back")),
        (old, None),
    ):
        agent = await seed_agent(cluster, org["id"], version=running)
        if stands is not None:
            await relay_says(cluster, org["id"], agent, *stands)
    listed = await control.client.get(RELEASES, headers=staff(control, "staff_support"))
    assert listed.status_code == 200
    first, second = listed.json()["releases"]
    assert (first["version"], first["running"], first["standing"]) == (
        new,
        1,
        {"waiting": 2, "rolled_back": 1},
    )
    assert (second["version"], second["running"], second["standing"]) == (old, 4, {})
    assert org["id"] not in listed.text

    body = signed_release("5.2.0")
    assert (await take(control, body, "staff_support")).status_code == 403
    denied = await control.client.patch(
        f"{RELEASES}/{new}", json={"rollout_percent": 1}, headers=staff(control, "staff_support")
    )
    assert denied.status_code == 403
    owner = control.auth(token, org["id"])
    assert (await control.client.get(RELEASES, headers=owner)).status_code == 403
    assert (await control.client.post(RELEASES, json=body, headers=owner)).status_code == 403
    assert (await control.client.get(RELEASES)).status_code == 401


async def relay_says(cluster: Any, org_id: str, agent: uuid.UUID, version: str, phase: str) -> None:
    conn = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)
            await conn.execute(
                "UPDATE bridge_agent SET update_version = $2, update_phase = $3, update_at = now() WHERE id = $1",
                agent,
                version,
                phase,
            )
    finally:
        await conn.close()


async def test_an_update_and_one_taken_back_are_in_the_organisations_audit_log(
    control: Any, cluster: Any
) -> None:
    _, org = await control.signup(f"Updates {uuid.uuid4().hex[:6]}", "IN")
    agent = await seed_agent(cluster, org["id"])
    conn = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    async with control.state.db.platform_tx() as s:
        await s.execute(delete(BridgeEvent))
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.org_id', $1, true)", org["id"])
        for kind, details in (
            ("updated", {"from": "1.0.0", "to": "1.1.0"}),
            ("update_rolled_back", {"version": "1.2.0"}),
        ):
            await conn.execute(
                "INSERT INTO bridge_event (org_id, agent_id, kind, details) VALUES ($1, $2, $3, $4)",
                uuid.UUID(org["id"]),
                agent,
                kind,
                json.dumps(details),
            )
    await conn.close()
    sweep = bridge.BridgeActivities(control.state.db, control.state.config, MemoryPublisher(), MemoryMailer())
    assert (await sweep.sweep()).audited == 2
    async with control.state.db.platform_tx() as s:
        events = await s.scalars(
            select(AuditEvent)
            .where(AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.target_type == "bridge_agent")
            .order_by(AuditEvent.id)
        )
        said = [(e.action, {k: v for k, v in e.details.items() if k != "at"}) for e in events]
    assert said == [
        ("bridge.agent_updated", {"from": "1.0.0", "to": "1.1.0"}),
        ("bridge.update_rolled_back", {"version": "1.2.0"}),
    ]
