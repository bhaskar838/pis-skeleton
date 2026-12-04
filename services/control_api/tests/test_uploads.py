"""Browser uploads (P1-T1b): tickets, panel limits, and the tusd hook protocol against a real Control DB."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.models import AuditEvent, Org, Source, SyncRun, Upload
from control_api.testing import TUS_HOOK_SECRET
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput

pytestmark = pytest.mark.integration

HOOKS = "/internal/tus/hooks"
KEY = {"X-DCS-Hook-Key": TUS_HOOK_SECRET}
MIB = 1024 * 1024
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def hook(
    kind: str,
    *,
    upload_id: str = "",
    size: int = 0,
    offset: int = 0,
    metadata: dict[str, str] | None = None,
    storage: dict[str, str] | None = None,
    deferred: bool = False,
    partial: bool = False,
    final: bool = False,
) -> dict[str, Any]:
    """A tusd v2 HTTP hook request body."""
    return {
        "Type": kind,
        "Event": {
            "Upload": {
                "ID": upload_id,
                "Size": size,
                "SizeIsDeferred": deferred,
                "Offset": offset,
                "MetaData": metadata,
                "IsPartial": partial,
                "IsFinal": final,
                "PartialUploads": None,
                "Storage": storage,
            },
            "HTTPRequest": {"Method": "POST", "URI": "/v1/tus/", "RemoteAddr": "10.0.0.9:5100", "Header": {}},
        },
    }


async def ticket(control: Any, token: str, org_id: str, **body: Any) -> Any:
    payload = {"filename": "members.xlsx", "size": 1234, "content_type": XLSX} | body
    return await control.client.post("/v1/uploads", json=payload, headers=control.auth(token, org_id))


async def send(control: Any, body: dict[str, Any]) -> dict[str, Any]:
    r = await control.client.post(HOOKS, json=body, headers=KEY)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")
    out: dict[str, Any] = r.json()
    return out


async def start_transfer(control: Any, tkt: dict[str, Any]) -> str:
    """Run pre-create for a ticket; returns the tus ID tusd would use."""
    size = tkt["upload"]["declared_size"]
    out = await send(
        control, hook("pre-create", size=size, metadata={"ticket": tkt["ticket"], "filename": "x"})
    )
    tus_id: str = out["ChangeFileInfo"]["ID"]
    return tus_id


def finished(control: Any, tus_id: str, declared: int, **overrides: Any) -> dict[str, Any]:
    storage = {"Type": "s3store", "Bucket": control.settings.s3_bucket, "Key": f"staging/{tus_id}"}
    args: dict[str, Any] = {
        "upload_id": f"{tus_id}+mpu.0001",
        "size": declared,
        "offset": declared,
        "storage": storage,
    }
    return hook("post-finish", **(args | overrides))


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


@pytest.fixture
async def owner_org(control: Any) -> tuple[str, dict[str, Any]]:
    token, org = await control.signup("Upload Co", "IN")
    return token, org


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    """Change panel settings for one test; every key touched is reset afterwards."""
    touched: list[str] = []
    actor = Actor.system("test")

    class Panel:
        async def set(self, key: str, value: Any) -> None:
            touched.append(key)
            await control.state.config.set(key, value, actor)

    yield Panel()
    for key in touched:
        await control.state.config.reset(key, actor)


# ------------------------------------------------------------------------------------------ tickets
async def test_ticket_then_transfer_then_ingest(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    r = await ticket(control, token, org["id"], filename="C:\\fakepath\\Members 2026.xlsx")
    assert r.status_code == 201, r.text
    tkt = r.json()
    up = tkt["upload"]
    assert up["status"] == "ticketed" and up["filename"] == "Members 2026.xlsx"
    assert up["declared_size"] == 1234 and up["content_type"] == XLSX and up["channel"] == "upload"
    assert tkt["tus_url"] == "http://tus.test/v1/tus/"
    assert tkt["max_bytes"] == 20480 * MIB
    expires = datetime.fromisoformat(tkt["expires_at"])
    assert timedelta(minutes=14) < expires - datetime.now(UTC) <= timedelta(minutes=15)

    row = await upload_row(control, up["id"])
    assert row.ticket_hash == hashlib.sha256(tkt["ticket"].encode()).digest()
    got = await control.client.get(f"/v1/uploads/{up['id']}", headers=control.auth(token, org["id"]))
    assert got.status_code == 200 and got.json()["status"] == "ticketed"
    assert tkt["ticket"] not in got.text and "ticket_hash" not in got.text and "staging" not in got.text

    # pre-create: our ID, metadata without the ticket
    out = await send(
        control, hook("pre-create", size=1234, metadata={"ticket": tkt["ticket"], "filename": "evil"})
    )
    info = out["ChangeFileInfo"]
    tus_id = info["ID"]
    assert tus_id.startswith(up["id"] + "-")
    assert info["MetaData"] == {"filename": "Members 2026.xlsx", "upload_id": up["id"]}
    row = await upload_row(control, up["id"])
    assert row.status == "uploading" and row.tus_id == tus_id and row.staging_key == f"staging/{tus_id}"

    # the ticket is single-use
    again = await send(control, hook("pre-create", size=1234, metadata={"ticket": tkt["ticket"]}))
    assert again["RejectUpload"] is True and again["HTTPResponse"]["StatusCode"] == 403

    # post-finish: received, run queued, ingest started on the ingest queue
    started_before = len(control.state.workflows.started)
    assert await send(control, finished(control, tus_id, 1234)) == {}
    row = await upload_row(control, up["id"])
    assert row.status == "uploaded" and row.size == 1234 and row.sync_run_id is not None
    async with control.state.db.platform_tx() as s:
        run = await s.get(SyncRun, row.sync_run_id)
    assert run is not None and run.status == "queued" and run.trigger == "upload"
    wf_id = f"wf:ingest:{org['tenant_id']}:{up['id']}"
    assert run.workflow_id == wf_id
    expected = IngestFileInput(
        upload_id=up["id"],
        org_id=org["id"],
        tenant_id=org["tenant_id"],
        source_id=up["source_id"],
        sync_run_id=str(row.sync_run_id),
    )
    assert control.state.workflows.started[started_before:] == [
        (INGEST_FILE_WORKFLOW, expected, wf_id, INGEST_TASK_QUEUE)
    ]

    # tusd retries a hook: same workflow ID again, no second run
    assert await send(control, finished(control, tus_id, 1234)) == {}
    assert [w[2] for w in control.state.workflows.started[started_before:]] == [wf_id, wf_id]
    async with control.state.db.platform_tx() as s:
        runs = (
            await s.execute(select(SyncRun.id).where(SyncRun.source_id == uuid.UUID(up["source_id"])))
        ).all()
    assert len(runs) == 1

    log = await actions(control, org["id"])
    assert log[-3:] == ["source.created", "file.upload_started", "file.received"]


async def test_default_source_is_created_once(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    first = (await ticket(control, token, org["id"])).json()["upload"]
    second = (await ticket(control, token, org["id"])).json()["upload"]
    assert first["source_id"] == second["source_id"]
    async with control.state.db.platform_tx() as s:
        src = await s.get(Source, uuid.UUID(first["source_id"]))
    assert src is not None and src.name == "File uploads" and src.channel == "upload"
    assert (await actions(control, org["id"])).count("source.created") == 1


async def test_explicit_source_must_accept_uploads(
    control: Any, owner_org: tuple[str, dict[str, Any]]
) -> None:
    token, org = owner_org
    org_id = uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        mail = Source(org_id=org_id, channel="email", name="Mailbox")
        paused = Source(org_id=org_id, channel="upload", name="Paused", status="paused")
        gone = Source(org_id=org_id, channel="upload", name="Gone", status="deleted")
        mine = Source(org_id=org_id, channel="upload", name="Branch uploads")
        s.add_all([mail, paused, gone, mine])
        await s.flush()
        ids = {"mail": str(mail.id), "paused": str(paused.id), "gone": str(gone.id), "mine": str(mine.id)}
    for key in ("mail", "paused"):
        r = await ticket(control, token, org["id"], source_id=ids[key])
        assert r.status_code == 409 and r.json()["type"].endswith("/source-not-accepting-uploads")
    for missing in (ids["gone"], str(uuid.uuid4())):
        assert (await ticket(control, token, org["id"], source_id=missing)).status_code == 404
    ok = await ticket(control, token, org["id"], source_id=ids["mine"])
    assert ok.status_code == 201 and ok.json()["upload"]["source_id"] == ids["mine"]


async def test_size_limit_comes_from_the_panel(
    control: Any, owner_org: tuple[str, dict[str, Any]], panel: Any
) -> None:
    token, org = owner_org
    too_big = await ticket(control, token, org["id"], size=20480 * MIB + 1)
    assert too_big.status_code == 413
    assert too_big.json()["type"].endswith("/upload-too-large") and too_big.json()["max_bytes"] == 20480 * MIB
    await panel.set("wheels.max_upload_mb", 1)
    control.state.config.invalidate()
    assert (await ticket(control, token, org["id"], size=MIB + 1)).status_code == 413
    ok = await ticket(control, token, org["id"], size=MIB)
    assert ok.status_code == 201 and ok.json()["max_bytes"] == MIB


async def test_concurrent_upload_limit(
    control: Any, owner_org: tuple[str, dict[str, Any]], panel: Any
) -> None:
    token, org = owner_org
    await panel.set("wheels.max_concurrent_uploads", 2)
    await panel.set("wheels.upload_ticket_minutes", 5)
    control.state.config.invalidate()
    a = (await ticket(control, token, org["id"])).json()
    b = (await ticket(control, token, org["id"])).json()
    assert datetime.fromisoformat(a["expires_at"]) - datetime.now(UTC) <= timedelta(minutes=5)
    blocked = await ticket(control, token, org["id"])
    assert blocked.status_code == 429
    assert blocked.json()["type"].endswith("/too-many-uploads") and blocked.json()["limit"] == 2

    # an expired ticket frees its slot; so does a finished or cancelled transfer
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(Upload)
            .where(Upload.id == uuid.UUID(a["upload"]["id"]))
            .values(ticket_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    c = await ticket(control, token, org["id"])
    assert c.status_code == 201
    tus_id = await start_transfer(control, b)
    assert (await ticket(control, token, org["id"])).status_code == 429  # uploading still holds a slot
    await send(control, hook("post-terminate", upload_id=f"{tus_id}+mpu"))
    assert (await ticket(control, token, org["id"])).status_code == 201

    # another org is not affected
    other_token, other_org = await control.signup("Other Upload Co", "IN")
    assert (await ticket(control, other_token, other_org["id"])).status_code == 201


async def test_org_must_be_active(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(org["id"])).values(status="failed"))
    r = await ticket(control, token, org["id"])
    assert r.status_code == 409 and r.json()["type"].endswith("/org-not-active")


async def test_upload_permissions(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    up = (await ticket(control, token, org["id"])).json()["upload"]
    analyst, email = await control.user()
    owner_h = control.auth(token, org["id"])
    inv = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": "analyst"}, headers=owner_h
    )
    assert inv.status_code == 201
    mail = next(m for m in reversed(control.state.mailer.sent) if m.to == email)
    invite = re.search(r"/auth/invite/([A-Za-z0-9_-]+)", mail.text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(analyst))
    ).status_code == 200
    h = control.auth(analyst, org["id"])
    denied = await control.client.post("/v1/uploads", json={"filename": "a.csv", "size": 1}, headers=h)
    assert denied.status_code == 403 and denied.json()["permission"] == "sources:write"
    hidden = await control.client.get(f"/v1/uploads/{up['id']}", headers=h)
    assert hidden.status_code == 403 and hidden.json()["permission"] == "sources:read"
    listed = await control.client.get("/v1/uploads", headers=h)
    assert listed.status_code == 403 and listed.json()["permission"] == "sources:read"
    forced = await control.client.post(f"/v1/uploads/{up['id']}/reingest", headers=h)
    assert forced.status_code == 403 and forced.json()["permission"] == "sources:write"
    assert (
        await control.client.post("/v1/uploads", json={"filename": "a.csv", "size": 1})
    ).status_code == 401
    unknown = await control.client.get(f"/v1/uploads/{uuid.uuid4()}", headers=owner_h)
    assert unknown.status_code == 404


async def test_reingest_needs_a_duplicate(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    h = control.auth(token, org["id"])
    up = (await ticket(control, token, org["id"])).json()["upload"]
    r = await control.client.post(f"/v1/uploads/{up['id']}/reingest", headers=h)
    assert r.status_code == 409 and r.json()["type"].endswith("/not-a-duplicate")
    assert (await control.client.post(f"/v1/uploads/{uuid.uuid4()}/reingest", headers=h)).status_code == 404


# --------------------------------------------------------------------------------------------- hooks
@pytest.mark.parametrize(
    ("url", "headers"),
    [
        (HOOKS, {}),
        (HOOKS, {"X-DCS-Hook-Key": "wrong"}),
        (HOOKS, {"X-DCS-Hook-Key": ""}),
        (HOOKS, {"X-DCS-Hook-Key": TUS_HOOK_SECRET[:-1]}),
        (f"{HOOKS}?key={TUS_HOOK_SECRET}", {}),  # the key is a header only, never a URL parameter
    ],
)
async def test_hooks_need_the_key(control: Any, url: str, headers: dict[str, str]) -> None:
    r = await control.client.post(url, json=hook("pre-create", size=1), headers=headers)
    assert r.status_code == 404
    junk = await control.client.post(url, content=b"not json", headers=headers)
    assert junk.status_code == 404  # nothing about the body before the key is checked


async def test_hooks_are_off_without_a_secret(control: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    monkeypatch.setattr(control.state.settings, "tus_hook_secret", SecretStr(""))
    empty = {"X-DCS-Hook-Key": ""}
    assert (await control.client.post(HOOKS, json=hook("pre-create"), headers=empty)).status_code == 404
    assert (await control.client.post(HOOKS, json=hook("pre-create"), headers=KEY)).status_code == 404


async def test_hook_route_is_not_in_the_openapi_document(control: Any) -> None:
    assert not any(p.startswith("/internal") for p in control.app.openapi()["paths"])


async def test_malformed_and_unknown_hooks(control: Any) -> None:
    bad = await control.client.post(HOOKS, content=b"{", headers=KEY)
    assert bad.status_code == 400 and bad.json()["type"].endswith("/invalid-hook")
    assert await send(control, hook("post-receive", upload_id="x")) == {}
    assert await send(control, finished(control, "nobody-knows-this-id", 5)) == {}
    assert await send(control, hook("post-terminate", upload_id="nobody")) == {}


async def test_pre_create_rejections(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    tkt = (await ticket(control, token, org["id"], size=100)).json()
    t = tkt["ticket"]

    async def refused(body: dict[str, Any]) -> tuple[int, str]:
        out = await send(control, body)
        assert out["RejectUpload"] is True and "ChangeFileInfo" not in out
        http = out["HTTPResponse"]
        return http["StatusCode"], http["Body"]

    assert (await refused(hook("pre-create", deferred=True, metadata={"ticket": t})))[0] == 400
    assert (await refused(hook("pre-create", size=100, partial=True, metadata={"ticket": t})))[0] == 400
    assert (await refused(hook("pre-create", size=100, final=True, metadata={"ticket": t})))[0] == 400
    assert (await refused(hook("pre-create", size=100)))[0] == 403
    assert (await refused(hook("pre-create", size=100, metadata={"ticket": "x" * 200})))[0] == 403
    assert (await refused(hook("pre-create", size=100, metadata={"ticket": "unknown-ticket"})))[0] == 403
    status, body = await refused(hook("pre-create", size=99, metadata={"ticket": t}))
    assert status == 400 and "size-mismatch" in body
    # none of the refusals used the ticket up
    assert (await upload_row(control, tkt["upload"]["id"])).status == "ticketed"
    assert "ChangeFileInfo" in await send(control, hook("pre-create", size=100, metadata={"ticket": t}))


async def test_expired_ticket_is_refused_and_marked(
    control: Any, owner_org: tuple[str, dict[str, Any]]
) -> None:
    token, org = owner_org
    tkt = (await ticket(control, token, org["id"])).json()
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(Upload)
            .where(Upload.id == uuid.UUID(tkt["upload"]["id"]))
            .values(ticket_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
    out = await send(control, hook("pre-create", size=1234, metadata={"ticket": tkt["ticket"]}))
    assert out["RejectUpload"] is True and out["HTTPResponse"]["StatusCode"] == 403
    assert (await upload_row(control, tkt["upload"]["id"])).status == "expired"


async def test_ticket_of_an_inactive_org_is_refused(
    control: Any, owner_org: tuple[str, dict[str, Any]]
) -> None:
    token, org = owner_org
    tkt = (await ticket(control, token, org["id"])).json()
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(org["id"])).values(status="deprovisioning"))
    out = await send(control, hook("pre-create", size=1234, metadata={"ticket": tkt["ticket"]}))
    assert out["RejectUpload"] is True and out["HTTPResponse"]["StatusCode"] == 403


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"offset": 1000}, "transfer-size"),
        ({"size": 1233, "offset": 1233}, "transfer-size"),
        (
            {"storage": {"Type": "s3store", "Bucket": "dcs-test", "Key": "staging/someone-else"}},
            "transfer-location",
        ),
        ({"storage": {"Type": "s3store", "Bucket": "other-bucket", "Key": None}}, None),
    ],
)
async def test_post_finish_checks_what_tusd_reports(
    control: Any, owner_org: tuple[str, dict[str, Any]], overrides: dict[str, Any], code: str | None
) -> None:
    token, org = owner_org
    tkt = (await ticket(control, token, org["id"])).json()
    tus_id = await start_transfer(control, tkt)
    started_before = len(control.state.workflows.started)
    assert await send(control, finished(control, tus_id, 1234, **overrides)) == {}
    row = await upload_row(control, tkt["upload"]["id"])
    if code is None:  # no object key reported: nothing to compare, the workflow verifies the object
        assert row.status == "uploaded"
        return
    assert row.status == "failed" and row.error == {"code": code} and row.sync_run_id is None
    assert len(control.state.workflows.started) == started_before
    assert (await actions(control, org["id"]))[-1] == "file.rejected"


async def test_post_terminate_cancels_a_transfer(control: Any, owner_org: tuple[str, dict[str, Any]]) -> None:
    token, org = owner_org
    tkt = (await ticket(control, token, org["id"])).json()
    tus_id = await start_transfer(control, tkt)
    assert await send(control, hook("post-terminate", upload_id=f"{tus_id}+mpu")) == {}
    assert (await upload_row(control, tkt["upload"]["id"])).status == "cancelled"
    assert (await actions(control, org["id"]))[-1] == "file.upload_cancelled"
    # a late post-finish for a cancelled upload changes nothing
    assert await send(control, finished(control, tus_id, 1234)) == {}
    assert (await upload_row(control, tkt["upload"]["id"])).status == "cancelled"


async def test_uploads_are_listed_newest_first(control: Any) -> None:
    token, org = await control.signup("Upload List Co", "IN")
    made = [
        (await ticket(control, token, org["id"], filename=f"f{i}.csv")).json()["upload"] for i in range(3)
    ]
    h = control.auth(token, org["id"])
    first = (await control.client.get("/v1/uploads", params={"limit": 2}, headers=h)).json()
    assert [u["filename"] for u in first["items"]] == ["f2.csv", "f1.csv"] and first["next_cursor"]
    rest = (
        await control.client.get(
            "/v1/uploads", params={"limit": 2, "cursor": first["next_cursor"]}, headers=h
        )
    ).json()
    assert [u["id"] for u in rest["items"]] == [made[0]["id"]] and rest["next_cursor"] is None
    by_source = await control.client.get("/v1/uploads", params={"source_id": made[0]["source_id"]}, headers=h)
    assert len(by_source.json()["items"]) == 3
    none = await control.client.get("/v1/uploads", params={"source_id": str(uuid.uuid4())}, headers=h)
    assert none.json() == {"items": [], "next_cursor": None}
