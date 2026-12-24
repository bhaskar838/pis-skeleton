"""A drive source's picks and fetched files (P4-T8a, ADR-0147): ``PUT /v1/sources/{id}/files`` keeps what the owner
picked, by count in the audit; ``sources.drive_files`` makes each fetched file an upload with a queued run, once."""

from __future__ import annotations

import base64
import dataclasses
import json
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import insert, select
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.audit import Actor
from control_api.config.catalog import GOOGLE_PICKER_API_KEY, GOOGLE_PICKER_APP_ID, oauth_client_id_key
from control_api.drive_files import DriveFileActivities
from control_api.models import AuditEvent, Credential, Source, SyncRun, TenantKey, Upload
from dcs_contracts.workflows import (
    BROWSE_DRIVE_WORKFLOW,
    DRIVE_LISTING_PURPOSE,
    BrowseDriveInput,
    BrowseDriveResult,
    DriveFile,
    DriveFilesInput,
    drive_listing_record,
    drive_upload_id,
)
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import build_aad

pytestmark = pytest.mark.integration

PICKS = [
    {"id": "1XyZordersCsv", "name": "orders.csv"},
    {"id": "01STOCK", "name": "stock.csv", "drive_id": "b!d1"},
]


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Drive Traders", "IN")
    return {"token": token, "id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


async def a_source(
    control: Any, org: dict[str, Any], catalog: str = "google_drive", channel: str = "api"
) -> str:
    source_id = uuid.uuid4()
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=uuid.UUID(org["id"]),
                catalog_id=catalog,
                channel=channel,
                name=f"{catalog} {source_id.hex[:6]}",
                config={"auth_type": "oauth2", "settings": {}, "streams": []},
                status="active",
            )
        )
    return str(source_id)


async def member(control: Any, o: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites",
        json={"email": email, "role": role},
        headers=control.auth(o["token"], o["id"]),
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return control.auth(token, o["id"])  # type: ignore[no-any-return]


async def test_the_owner_picks_files_and_the_audit_counts_them(control: Any, org: dict[str, Any]) -> None:
    source = await a_source(control, org)
    r = await control.client.put(f"/v1/sources/{source}/files", json={"files": PICKS}, headers=org["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["api"]["files"] == [
        {"id": "1XyZordersCsv", "name": "orders.csv", "drive_id": None},
        {"id": "01STOCK", "name": "stock.csv", "drive_id": "b!d1"},
    ]
    async with control.state.db.platform_tx() as s:
        row = (await s.execute(select(Source).where(Source.id == uuid.UUID(source)))).scalar_one()
        details = (
            await s.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.target_id == source, AuditEvent.action == "source.updated"
                )
            )
        ).all()
    assert row.config["files"] == PICKS and row.config["auth_type"] == "oauth2"
    assert details == [{"files": 2}]  # never a name

    listed = await control.client.get("/v1/sources", headers=org["headers"])
    (mine,) = [s for s in listed.json() if s["id"] == source]
    assert [f["id"] for f in mine["api"]["files"]] == ["1XyZordersCsv", "01STOCK"]


@pytest.mark.parametrize(
    "files",
    [
        [],
        [{"id": "a/b", "name": "x"}],
        [{"id": "a", "name": ""}],
        [{"id": "a", "name": "x", "extra": 1}],
        [{"id": "a", "name": "x"}, {"id": "a", "name": "y"}],
        [{"id": f"f{i}", "name": "x"} for i in range(51)],
    ],
)
async def test_what_a_picker_could_not_have_answered_is_refused(
    control: Any, org: dict[str, Any], files: list[Any]
) -> None:
    source = await a_source(control, org)
    r = await control.client.put(f"/v1/sources/{source}/files", json={"files": files}, headers=org["headers"])
    assert r.status_code == 422, r.text


async def test_only_a_drive_source_of_ones_own_keeps_picks_and_only_its_managers_set_them(
    control: Any, org: dict[str, Any]
) -> None:
    other = await a_source(control, org, catalog="hubspot")
    r = await control.client.put(f"/v1/sources/{other}/files", json={"files": PICKS}, headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("not-a-drive")
    mine = await a_source(control, org)
    viewer = await member(control, org, "viewer")
    assert (
        await control.client.put(f"/v1/sources/{mine}/files", json={"files": PICKS}, headers=viewer)
    ).status_code == 403
    token, theirs = await control.signup("Other Traders", "IN")
    r = await control.client.put(
        f"/v1/sources/{mine}/files", json={"files": PICKS}, headers=control.auth(token, theirs["id"])
    )
    assert r.status_code == 404


def fetched(control: Any, org: dict[str, Any], run: str, key: str, version: str, size: int = 12) -> DriveFile:
    upload = drive_upload_id(run, key, version)
    return DriveFile(
        upload,
        key,
        "orders\n.csv",
        version,
        size,
        f"{control.settings.s3_staging_prefix}drive/{org['tenant']}/{upload}",
        "text/csv",
    )


async def test_each_fetched_file_becomes_an_upload_with_a_queued_run_once(
    control: Any, org: dict[str, Any]
) -> None:
    source, run = await a_source(control, org), str(uuid.uuid4())
    files = [fetched(control, org, run, "a", "v1"), fetched(control, org, run, "b", "v2")]
    acts = DriveFileActivities(control.settings, control.state.db)
    inp = DriveFilesInput(org["id"], org["tenant"], source, run, files)
    first = await ActivityEnvironment().run(acts.drive_files, inp)
    again = await ActivityEnvironment().run(acts.drive_files, inp)  # a retried hand-over makes nothing twice
    assert first == again and [i.upload_id for i in first.ingests] == [f.upload_id for f in files]
    async with control.state.db.platform_tx() as s:
        uploads = (await s.scalars(select(Upload).where(Upload.source_id == uuid.UUID(source)))).all()
        runs = (await s.scalars(select(SyncRun).where(SyncRun.source_id == uuid.UUID(source)))).all()
        received = (
            await s.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == "file.received"
                )
            )
        ).all()
    assert (
        sorted((u.channel, u.status, u.filename, u.size, u.content_type) for u in uploads)
        == [("drive", "uploaded", "orders .csv", 12, "text/csv")] * 2
    )
    assert sorted((r.trigger, r.status) for r in runs) == [("drive", "queued")] * 2
    assert {r.workflow_id for r in runs} == {f"wf:ingest:{org['tenant']}:{f.upload_id}" for f in files}
    assert {i.sync_run_id for i in first.ingests} == {str(r.id) for r in runs}
    assert len(received) == 2 and all(d["channel"] == "drive" and "name" not in d for d in received)


async def test_a_paired_machines_files_become_uploads_of_their_own_channel(
    control: Any, org: dict[str, Any]
) -> None:
    """P5-T3d2 (ADR-0160 §7): the same hand-over, for a source of channel ``bridge`` and its own staging folder."""
    source, run = await a_source(control, org, catalog="tally_prime", channel="bridge"), str(uuid.uuid4())
    drive = fetched(control, org, run, "ledgers.xml", "ab" * 32)
    file = dataclasses.replace(drive, staging_key=drive.staging_key.replace("/drive/", "/bridge/"))
    acts = DriveFileActivities(control.settings, control.state.db)
    good = DriveFilesInput(org["id"], org["tenant"], source, run, [file], "bridge")
    assert len((await ActivityEnvironment().run(acts.drive_files, good)).ingests) == 1
    async with control.state.db.platform_tx() as s:
        upload = await s.get(Upload, uuid.UUID(file.upload_id))
        ran = (await s.scalars(select(SyncRun).where(SyncRun.source_id == uuid.UUID(source)))).one()
    assert (upload.channel, upload.status, ran.trigger, ran.status) == (
        "bridge",
        "uploaded",
        "bridge",
        "queued",
    )
    a_drives = await a_source(control, org)
    for wrong in (
        dataclasses.replace(good, channel="drive", files=[drive]),  # a machine's source is no drive
        dataclasses.replace(good, source_id=a_drives),  # nor the other way round
        dataclasses.replace(good, files=[drive]),  # the drives' folder
        dataclasses.replace(good, channel="upload"),
    ):
        with pytest.raises(ApplicationError) as err:
            await ActivityEnvironment().run(acts.drive_files, wrong)
        assert err.value.type == "DriveFilesRefused"


async def test_a_hand_over_that_is_not_the_sources_own_is_refused(control: Any, org: dict[str, Any]) -> None:
    acts = DriveFileActivities(control.settings, control.state.db)
    source, run = await a_source(control, org), str(uuid.uuid4())
    good = fetched(control, org, run, "a", "v1")
    cases = [
        DriveFilesInput(
            org["id"], org["tenant"], source, run, [good.__class__(**{**good.__dict__, "staging_key": "x"})]
        ),
        DriveFilesInput(
            org["id"], org["tenant"], source, run, [good.__class__(**{**good.__dict__, "version": "v9"})]
        ),
        DriveFilesInput(
            org["id"],
            "t_zzzzzzzzzz",
            source,
            run,
            [fetched(control, {"tenant": "t_zzzzzzzzzz"}, run, "a", "v1")],
        ),
        DriveFilesInput(
            org["id"], org["tenant"], await a_source(control, org, catalog="hubspot"), run, [good]
        ),
        DriveFilesInput(
            org["id"], org["tenant"], source, run, [good.__class__(**{**good.__dict__, "size": -1})]
        ),
    ]
    for inp in cases:
        with pytest.raises(ApplicationError) as err:
            await ActivityEnvironment().run(acts.drive_files, inp)
        assert err.value.type == "DriveFilesRefused" and err.value.non_retryable


# ------------------------------------------------------------------------------------- picking (P4-T8b, ADR-0148)
async def with_token(control: Any, org: dict[str, Any], source: str) -> None:
    """A stored sign-in for the source; control-api only asks whether it holds one."""
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Credential).values(
                org_id=uuid.UUID(org["id"]),
                source_id=uuid.UUID(source),
                kind="oauth_token",
                ciphertext=b"sealed",
                nonce=b"n" * 12,
                aad="x",
            )
        )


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


async def test_google_drive_is_picked_in_googles_picker_with_the_panels_values(
    control: Any, org: dict[str, Any], panel: Any
) -> None:
    source = await a_source(control, org)
    r = await control.client.get(f"/v1/sources/{source}/picker", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("credential-missing")  # signed in first
    await with_token(control, org, source)
    r = await control.client.get(f"/v1/sources/{source}/picker", headers=org["headers"])
    assert r.status_code == 503 and r.json()["type"].endswith("picker-unavailable")
    await panel(oauth_client_id_key("google"), "123-dcs.apps.googleusercontent.com")
    await panel(GOOGLE_PICKER_API_KEY, "AIzaPickerKey")
    await panel(GOOGLE_PICKER_APP_ID, "123456789012")
    r = await control.client.get(f"/v1/sources/{source}/picker", headers=org["headers"])
    assert r.status_code == 200, r.text
    assert r.json() == {
        "mode": "google",
        "client_id": "123-dcs.apps.googleusercontent.com",
        "api_key": "AIzaPickerKey",
        "app_id": "123456789012",
        "scope": "https://www.googleapis.com/auth/drive.file",
        "url": None,
    }
    # Google's drive.file reaches only what its Picker picks: DCS lists nothing of it
    r = await control.client.get(f"/v1/sources/{source}/drive", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("picked-in-the-browser")


async def sealed_listing(
    control: Any, org: dict[str, Any], inp: BrowseDriveInput, doc: dict[str, Any]
) -> BrowseDriveResult:
    async with control.state.db.platform_tx() as s:
        key = await s.get(TenantKey, uuid.UUID(org["id"]))
    tkey = VaultTenantKey(org["tenant"], key.kms_key_arn, bytes(key.wrapped_dek))
    aad = build_aad(org["tenant"], DRIVE_LISTING_PURPOSE, drive_listing_record(inp.source_id, inp.request_id))
    sealed = await control.state.vault.seal(tkey, json.dumps(doc).encode(), aad)
    return BrowseDriveResult(
        True, None, base64.b64encode(sealed.ciphertext).decode(), base64.b64encode(sealed.nonce).decode()
    )


async def test_dcs_lists_a_onedrive_folder_through_the_acquire_worker_sealed_end_to_end(
    control: Any, org: dict[str, Any]
) -> None:
    source = await a_source(control, org, catalog="onedrive")
    await with_token(control, org, source)
    asked: list[BrowseDriveInput] = []
    doc = {
        "entries": [{"id": "01R", "name": "Reports", "folder": True, "size": None, "drive_id": "b!d"}],
        "more": True,
    }

    async def acquire(inp: BrowseDriveInput) -> BrowseDriveResult:
        asked.append(inp)
        return await sealed_listing(control, org, inp, doc)

    control.state.workflows.handlers[BROWSE_DRIVE_WORKFLOW] = acquire
    try:
        r = await control.client.get(f"/v1/sources/{source}/picker", headers=org["headers"])
        assert r.json()["mode"] == "browse"
        r = await control.client.get(
            f"/v1/sources/{source}/drive", params={"folder": "01R", "drive": "b!d"}, headers=org["headers"]
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"entries": doc["entries"], "more": True, "reason": None}
        assert (asked[0].folder_id, asked[0].drive_id, asked[0].tenant_id) == ("01R", "b!d", org["tenant"])

        async def refused(inp: BrowseDriveInput) -> BrowseDriveResult:
            return BrowseDriveResult(False, "unauthorized")

        control.state.workflows.handlers[BROWSE_DRIVE_WORKFLOW] = refused
        r = await control.client.get(f"/v1/sources/{source}/drive", headers=org["headers"])
        assert r.json() == {"entries": [], "more": False, "reason": "unauthorized"}

        async def borrowed(inp: BrowseDriveInput) -> BrowseDriveResult:
            # sealed for another request: the AAD does not match, so it is not opened
            other = BrowseDriveInput(inp.org_id, inp.tenant_id, inp.source_id, "another-request")
            return await sealed_listing(control, org, other, doc)

        control.state.workflows.handlers[BROWSE_DRIVE_WORKFLOW] = borrowed
        r = await control.client.get(f"/v1/sources/{source}/drive", headers=org["headers"])
        assert r.status_code == 502 and r.json()["type"].endswith("browse-unreadable")
        bad = await control.client.get(
            f"/v1/sources/{source}/drive", params={"folder": "../x"}, headers=org["headers"]
        )
        assert bad.status_code == 422
    finally:
        control.state.workflows.handlers.pop(BROWSE_DRIVE_WORKFLOW, None)
    viewer = await member(control, org, "viewer")
    assert (await control.client.get(f"/v1/sources/{source}/drive", headers=viewer)).status_code == 403
    hub = await a_source(control, org, catalog="hubspot")
    r = await control.client.get(f"/v1/sources/{hub}/picker", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("not-a-drive")
