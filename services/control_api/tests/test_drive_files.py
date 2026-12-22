"""A drive source's picks and fetched files (P4-T8a, ADR-0147): ``PUT /v1/sources/{id}/files`` keeps what the owner
picked, by count in the audit; ``sources.drive_files`` makes each fetched file an upload with a queued run, once."""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from sqlalchemy import insert, select
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.drive_files import DriveFileActivities
from control_api.models import AuditEvent, Source, SyncRun, Upload
from dcs_contracts.workflows import DriveFile, DriveFilesInput, drive_upload_id

pytestmark = pytest.mark.integration

PICKS = [
    {"id": "1XyZordersCsv", "name": "orders.csv"},
    {"id": "01STOCK", "name": "stock.csv", "drive_id": "b!d1"},
]


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Drive Traders", "IN")
    return {"token": token, "id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


async def a_source(control: Any, org: dict[str, Any], catalog: str = "google_drive") -> str:
    source_id = uuid.uuid4()
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=uuid.UUID(org["id"]),
                catalog_id=catalog,
                channel="api",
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
