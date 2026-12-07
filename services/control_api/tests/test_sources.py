"""Sources and runs (P1-T12b2, ADR-0039): S-01 numbers, run history and detail, rename and pause on every channel,
and retrying a stored file, on a real Control DB. Runs are finished by writing what ``ingest.finish`` writes."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from control_api.audit import Actor
from control_api.models import AuditEvent, InboundAddress, Source, SyncRun, Upload
from control_api.testing import TUS_HOOK_SECRET
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput

pytestmark = pytest.mark.integration

HOOKS = "/internal/tus/hooks"
KEY = {"X-DCS-Hook-Key": TUS_HOOK_SECRET}


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor)


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Sources Traders", "IN")
    return {"token": token, "org": o, "id": o["id"], "headers": control.auth(token, o["id"])}


def _hook(kind: str, **upload: Any) -> dict[str, Any]:
    base = {
        "ID": "",
        "Size": 0,
        "SizeIsDeferred": False,
        "Offset": 0,
        "MetaData": None,
        "IsPartial": False,
        "IsFinal": False,
        "PartialUploads": None,
        "Storage": None,
    }
    return {
        "Type": kind,
        "Event": {
            "Upload": base | upload,
            "HTTPRequest": {"Method": "POST", "URI": "/v1/tus/", "RemoteAddr": "10.0.0.9:5100", "Header": {}},
        },
    }


async def receive(control: Any, o: dict[str, Any], filename: str, size: int = 100) -> tuple[str, str]:
    """A browser upload all the way to "uploaded": returns (upload id, run id)."""
    r = await control.client.post(
        "/v1/uploads", json={"filename": filename, "size": size}, headers=o["headers"]
    )
    assert r.status_code == 201, r.text
    tkt = r.json()
    pre = await control.client.post(
        HOOKS,
        json=_hook("pre-create", Size=size, MetaData={"ticket": tkt["ticket"], "filename": filename}),
        headers=KEY,
    )
    tus_id = pre.json()["ChangeFileInfo"]["ID"]
    storage = {"Type": "s3store", "Bucket": control.settings.s3_bucket, "Key": f"staging/{tus_id}"}
    fin = await control.client.post(
        HOOKS,
        json=_hook("post-finish", ID=f"{tus_id}+mpu.0001", Size=size, Offset=size, Storage=storage),
        headers=KEY,
    )
    assert fin.status_code == 200, fin.text
    async with control.state.db.platform_tx() as s:
        upload = await s.get(Upload, uuid.UUID(tkt["upload"]["id"]))
        assert upload is not None and upload.sync_run_id is not None
        return str(upload.id), str(upload.sync_run_id)


async def finish(
    control: Any,
    upload_id: str,
    run_id: str,
    outcome: str,
    reason: str | None = None,
    stats: dict[str, Any] | None = None,
    *,
    landed: bool = True,
) -> None:
    """What ``ingest.land`` and ``ingest.finish`` leave behind."""
    upload_status, run_status = {
        "ingested": ("ingested", "succeeded"),
        "quarantined": ("quarantined", "quarantined"),
        "failed": ("failed", "failed"),
    }[outcome]
    now = datetime.now(UTC)
    async with control.state.db.platform_tx() as s:
        upload = await s.get(Upload, uuid.UUID(upload_id))
        run = await s.get(SyncRun, uuid.UUID(run_id))
        assert upload is not None and run is not None
        if landed:
            upload.landing_key = f"tenants/t/landing/{upload_id}"
            upload.sha256 = "ab" * 32
        upload.status = upload_status
        upload.error = {"code": reason} if reason else None
        run.status, run.started_at, run.finished_at = run_status, now, now
        run.stats = {**(run.stats or {}), **(stats or {}), "outcome": outcome} | (
            {"reason": reason} if reason else {}
        )
        run.error = {"code": reason} if outcome == "failed" and reason else None


PARSED = {
    "scan": {"verdict": "clean", "signature": None, "engine": "ClamAV 1.4.1", "segments": 1, "limits": []},
    "sniff": {
        "format": "xlsx",
        "mime": "application/zip",
        "extension": "xlsx",
        "encoding": None,
        "flags": [],
    },
    "parse": {"parser": "spreadsheet", "datasets": 2, "rows": 120, "parts": 2, "detail": "2 sheets read"},
    "manifest": {"key": "tenants/t/bronze/x/_manifests/batch=1.json", "streams": 2},
}


async def actions(control: Any, org_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id))
            .order_by(AuditEvent.id)
        )
    return [(a, d or {}) for a, d in rows.tuples()]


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


# ------------------------------------------------------------------------------------- S-01 / S-08
async def test_overview_numbers_come_from_the_runs(control: Any, org: dict[str, Any]) -> None:
    r = await control.client.get("/v1/sources", headers=org["headers"])
    assert r.status_code == 200 and r.json() == []  # no source until the first file

    ok_upload, ok_run = await receive(control, org, "members.xlsx")
    await finish(
        control,
        ok_upload,
        ok_run,
        "ingested",
        stats=PARSED | {"register": {"batch_id": ok_run, "datasets": 2}},
    )
    bad_upload, bad_run = await receive(control, org, "stock.csv")
    await finish(control, bad_upload, bad_run, "failed", "INTERNAL_ERROR")
    odd_upload, odd_run = await receive(control, org, "movie.mp4")
    await finish(
        control, odd_upload, odd_run, "quarantined", "UNSUPPORTED_FORMAT", {"sniff": {"format": "media"}}
    )
    pending_upload, pending_run = await receive(control, org, "later.xlsx")  # still queued

    r = await control.client.get("/v1/sources", headers=org["headers"])
    assert r.status_code == 200, r.text
    [src] = r.json()
    assert src["name"] == "File uploads" and src["channel"] == "upload" and src["status"] == "active"
    assert (src["files"], src["runs"], src["rows"], src["problems"]) == (4, 4, 120, 2)
    assert src["last_success_at"] is not None
    assert src["last_run"]["id"] == pending_run and src["last_run"]["status"] == "queued"
    assert src["last_run"]["filename"] == "later.xlsx" and src["last_run"]["upload_id"] == pending_upload

    one = await control.client.get(f"/v1/sources/{src['id']}", headers=org["headers"])
    assert one.status_code == 200 and one.json() == src

    assert (await control.client.get("/v1/sources?channel=email", headers=org["headers"])).json() == []
    assert len((await control.client.get("/v1/sources?status=active", headers=org["headers"])).json()) == 1
    assert (await control.client.get("/v1/sources?status=deleted", headers=org["headers"])).status_code == 422
    assert (
        await control.client.get(f"/v1/sources/{uuid.uuid4()}", headers=org["headers"])
    ).status_code == 404

    page = await control.client.get(f"/v1/sources/{src['id']}/runs?limit=3", headers=org["headers"])
    assert page.status_code == 200, page.text
    body = page.json()
    assert [x["id"] for x in body["items"]] == [pending_run, odd_run, bad_run]
    queued, quarantined, failed = body["items"]
    assert queued["outcome"] is None and queued["retryable"] is False and queued["trigger"] == "upload"
    assert quarantined["reason"] == "UNSUPPORTED_FORMAT" and quarantined["retryable"] is False
    assert (
        failed["reason"] == "INTERNAL_ERROR"
        and failed["retryable"] is True
        and failed["filename"] == "stock.csv"
    )
    rest = await control.client.get(
        f"/v1/sources/{src['id']}/runs?limit=3&cursor={body['next_cursor']}", headers=org["headers"]
    )
    [done] = rest.json()["items"]
    assert rest.json()["next_cursor"] is None
    assert (
        done["id"] == ok_run
        and done["rows"] == 120
        and done["datasets"] == 2
        and done["outcome"] == "ingested"
    )


async def test_run_detail(control: Any, org: dict[str, Any]) -> None:
    upload_id, run_id = await receive(control, org, "members.xlsx", size=4096)
    batch = str(uuid.uuid4())
    await finish(
        control,
        upload_id,
        run_id,
        "ingested",
        stats=PARSED | {"register": {"batch_id": batch, "datasets": 2}},
    )
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()

    r = await control.client.get(f"/v1/sources/{src['id']}/runs/{run_id}", headers=org["headers"])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["source_name"] == "File uploads" and d["channel"] == "upload" and d["attempt"] == 1
    assert d["filename"] == "members.xlsx" and d["size"] == 4096 and d["sha256"] == "ab" * 32
    assert (d["scan_verdict"], d["scan_engine"], d["malware"]) == ("clean", "ClamAV 1.4.1", None)
    assert (d["format"], d["mime"], d["flags"]) == ("xlsx", "application/zip", [])
    assert (d["parser"], d["datasets"], d["rows"], d["parts"]) == ("spreadsheet", 2, 120, 2)
    assert d["detail"] == "2 sheets read" and d["batch_id"] == batch and d["archive"] is None
    assert "manifest" not in d  # storage keys stay inside

    archive = {
        "ok": True,
        "entries": 5,
        "members": 4,
        "parsed": 3,
        "quarantined": {"CORRUPT_FILE": 1},
        "detail": "",
    }
    up2, run2 = await receive(control, org, "bundle.zip")
    await finish(
        control, up2, run2, "quarantined", "MALWARE_DETECTED", {"archive": archive | {"signature": "Eicar"}}
    )
    d2 = (await control.client.get(f"/v1/sources/{src['id']}/runs/{run2}", headers=org["headers"])).json()
    assert d2["malware"] == "Eicar" and d2["reason"] == "MALWARE_DETECTED"
    assert d2["archive"] == {"entries": 5, "members": 4, "parsed": 3, "quarantined": {"CORRUPT_FILE": 1}}

    other = str(uuid.uuid4())
    assert (
        await control.client.get(f"/v1/sources/{other}/runs/{run_id}", headers=org["headers"])
    ).status_code == 404
    assert (await control.client.get(f"/v1/sources/{other}/runs", headers=org["headers"])).status_code == 404


# ------------------------------------------------------------------------------------------- retry
async def test_retry_runs_the_stored_file_again(control: Any, org: dict[str, Any], panel: Any) -> None:
    upload_id, run_id = await receive(control, org, "stock.csv")
    await finish(control, upload_id, run_id, "failed", "INTERNAL_ERROR", {"scan": PARSED["scan"]})
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    base = f"/v1/sources/{src['id']}/runs"
    control.state.workflows.started.clear()

    r = await control.client.post(f"{base}/{run_id}/retry", headers=org["headers"])
    assert r.status_code == 202, r.text
    new = r.json()
    assert new["id"] != run_id and new["status"] == "queued" and new["trigger"] == "manual"
    assert new["retry_of"] == run_id and new["attempt"] == 2 and new["upload_id"] == upload_id
    [(wf, arg, wf_id, queue)] = control.state.workflows.started
    assert wf == INGEST_FILE_WORKFLOW and queue == INGEST_TASK_QUEUE
    assert wf_id == f"wf:ingest:{org['org']['tenant_id']}:{upload_id}.retry1"
    assert arg == IngestFileInput(
        upload_id=upload_id,
        org_id=org["id"],
        tenant_id=org["org"]["tenant_id"],
        source_id=src["id"],
        sync_run_id=new["id"],
    )
    async with control.state.db.platform_tx() as s:
        upload = await s.get(Upload, uuid.UUID(upload_id))
        new_row = await s.get(SyncRun, uuid.UUID(new["id"]))
        old_row = await s.get(SyncRun, uuid.UUID(run_id))
    assert upload is not None and upload.status == "uploaded" and upload.error is None
    assert (
        upload.sync_run_id == uuid.UUID(new["id"]) and upload.landing_key
    )  # the stored original, not resent
    assert new_row is not None and new_row.workflow_id == wf_id and new_row.upload_id == uuid.UUID(upload_id)
    assert old_row is not None and old_row.stats["reason"] == "INTERNAL_ERROR"
    assert (
        "file.retry_requested",
        {"retry_of": run_id, "sync_run_id": new["id"], "attempt": 2},
    ) in await actions(control, org["id"])

    # The old run keeps its story but can no longer be retried; the new one is running.
    old = (await control.client.get(f"{base}/{run_id}", headers=org["headers"])).json()
    assert old["reason"] == "INTERNAL_ERROR" and old["retryable"] is False and old["filename"] == "stock.csv"
    again = await control.client.post(f"{base}/{run_id}/retry", headers=org["headers"])
    assert again.status_code == 409 and again.json()["type"].endswith("/run-not-retryable")
    assert (await control.client.post(f"{base}/{new['id']}/retry", headers=org["headers"])).status_code == 409

    # A limit per file (panel): the second retry is refused when only one is allowed.
    await panel("wheels.max_run_retries", 1)
    await finish(control, upload_id, new["id"], "quarantined", "PARSE_TIMEOUT")
    limited = await control.client.post(f"{base}/{new['id']}/retry", headers=org["headers"])
    assert limited.status_code == 409 and limited.json()["type"].endswith("/retry-limit")
    await panel("wheels.max_run_retries", 2)
    assert (await control.client.post(f"{base}/{new['id']}/retry", headers=org["headers"])).status_code == 202


async def test_only_passing_failures_of_stored_files_are_retried(control: Any, org: dict[str, Any]) -> None:
    corrupt_up, corrupt_run = await receive(control, org, "broken.xlsx")
    await finish(control, corrupt_up, corrupt_run, "quarantined", "CORRUPT_FILE")
    lost_up, lost_run = await receive(control, org, "lost.csv")
    await finish(control, lost_up, lost_run, "failed", "INTERNAL_ERROR", landed=False)  # never stored
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    base = f"/v1/sources/{src['id']}/runs"
    for run in (corrupt_run, lost_run):
        r = await control.client.post(f"{base}/{run}/retry", headers=org["headers"])
        assert r.status_code == 409 and r.json()["type"].endswith("/run-not-retryable")
    assert (
        await control.client.post(f"{base}/{uuid.uuid4()}/retry", headers=org["headers"])
    ).status_code == 404

    # A paused source runs nothing new.
    ok_up, ok_run = await receive(control, org, "retry.csv")
    await finish(control, ok_up, ok_run, "failed", "INTERNAL_ERROR")
    assert (
        await control.client.patch(
            f"/v1/sources/{src['id']}", json={"status": "paused"}, headers=org["headers"]
        )
    ).status_code == 200
    paused = await control.client.post(f"{base}/{ok_run}/retry", headers=org["headers"])
    assert paused.status_code == 409 and paused.json()["type"].endswith("/source-paused")


# ------------------------------------------------------------------------------------ rename / pause
async def test_rename_and_pause_the_upload_source(control: Any, org: dict[str, Any]) -> None:
    await receive(control, org, "first.csv")
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    path = f"/v1/sources/{src['id']}"

    r = await control.client.patch(path, json={"name": "  Shop   uploads "}, headers=org["headers"])
    assert r.status_code == 200 and r.json()["name"] == "Shop uploads"
    r = await control.client.patch(path, json={"status": "paused"}, headers=org["headers"])
    assert r.status_code == 200 and r.json()["status"] == "paused"
    refused = await control.client.post(
        "/v1/uploads", json={"filename": "a.csv", "size": 10}, headers=org["headers"]
    )
    assert refused.status_code == 409 and refused.json()["type"].endswith("/source-paused")
    assert (
        await control.client.patch(path, json={"status": "active"}, headers=org["headers"])
    ).status_code == 200
    accepted = await control.client.post(
        "/v1/uploads", json={"filename": "a.csv", "size": 10}, headers=org["headers"]
    )
    assert accepted.status_code == 201, accepted.text

    updates = [d for a, d in await actions(control, org["id"]) if a == "source.updated"]
    assert updates == [{"renamed": True}, {"status": "paused"}, {"status": "active"}]  # never the name itself
    same = await control.client.patch(path, json={"name": "Shop uploads"}, headers=org["headers"])
    assert same.status_code == 200
    assert (
        len([a for a, _ in await actions(control, org["id"]) if a == "source.updated"]) == 3
    )  # nothing changed

    for bad in (
        {},
        {"status": "error"},
        {"status": "deleted"},
        {"name": "   "},
        {"name": "x" * 121},
        {"channel": "sftp"},
    ):
        assert (await control.client.patch(path, json=bad, headers=org["headers"])).status_code == 422, bad


async def test_email_source_pause_is_the_address_switch(control: Any, org: dict[str, Any]) -> None:
    created = await control.client.post("/v1/inbound-address", headers=org["headers"])
    assert created.status_code == 201, created.text
    source_id = created.json()["source_id"]
    path = f"/v1/sources/{source_id}"

    assert (
        await control.client.patch(path, json={"status": "paused"}, headers=org["headers"])
    ).status_code == 200
    address = (await control.client.get("/v1/inbound-address", headers=org["headers"])).json()
    assert address["status"] == "disabled"

    r = await control.client.patch("/v1/inbound-address", json={"status": "active"}, headers=org["headers"])
    assert r.status_code == 200
    assert (await control.client.get(path, headers=org["headers"])).json()["status"] == "active"
    r = await control.client.patch("/v1/inbound-address", json={"status": "disabled"}, headers=org["headers"])
    assert (await control.client.get(path, headers=org["headers"])).json()["status"] == "paused"

    # Names stay unique per organisation.
    await receive(control, org, "first.csv")
    sources = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    upload_src = next(s for s in sources if s["channel"] == "upload")
    email_src = next(s for s in sources if s["channel"] == "email")
    clash = await control.client.patch(
        f"/v1/sources/{upload_src['id']}", json={"name": email_src["name"].upper()}, headers=org["headers"]
    )
    assert clash.status_code == 409 and clash.json()["type"].endswith("/source-name-taken")

    async with control.state.db.platform_tx() as s:
        row = (
            await s.execute(select(InboundAddress).where(InboundAddress.source_id == uuid.UUID(source_id)))
        ).scalar_one()
        src = await s.get(Source, uuid.UUID(source_id))
    assert row.status == "disabled" and src is not None and src.status == "paused"


async def test_sftp_source_pause_refuses_new_files(control: Any, org: dict[str, Any]) -> None:
    async with control.state.db.platform_tx() as s:
        src = Source(org_id=uuid.UUID(org["id"]), channel="sftp", name="SFTP drop", config={})
        s.add(src)
        await s.flush()
        source_id = str(src.id)
    r = await control.client.patch(
        f"/v1/sources/{source_id}", json={"status": "paused"}, headers=org["headers"]
    )
    assert r.status_code == 200 and r.json()["status"] == "paused"
    async with control.state.db.platform_tx() as s:
        row = await s.get(Source, uuid.UUID(source_id))
    assert row is not None and row.status == "paused"  # what the gateway's open checks (source-not-active)


# ------------------------------------------------------------------------------------------- roles
async def test_data_managers_work_with_sources_and_others_do_not(control: Any, org: dict[str, Any]) -> None:
    upload_id, run_id = await receive(control, org, "stock.csv")
    await finish(control, upload_id, run_id, "failed", "INTERNAL_ERROR")
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    runs = f"/v1/sources/{src['id']}/runs"
    for role in ("analyst", "viewer"):  # no sources:read (policies.yaml)
        h = await member(control, org, role)
        assert (await control.client.get("/v1/sources", headers=h)).status_code == 403
        assert (await control.client.get(f"{runs}/{run_id}", headers=h)).status_code == 403
        assert (await control.client.post(f"{runs}/{run_id}/retry", headers=h)).status_code == 403
    manager = await member(control, org, "data_manager")
    assert (await control.client.get(f"{runs}/{run_id}", headers=manager)).status_code == 200
    r = await control.client.patch(f"/v1/sources/{src['id']}", json={"name": "Shop files"}, headers=manager)
    assert r.status_code == 200 and r.json()["name"] == "Shop files"
    assert (await control.client.post(f"{runs}/{run_id}/retry", headers=manager)).status_code == 202

    other_token, other = await control.signup("Other Traders", "IN")
    stranger = control.auth(other_token, other["id"])
    assert (await control.client.get(f"/v1/sources/{src['id']}", headers=stranger)).status_code == 404
    assert (
        await control.client.get(f"/v1/sources/{src['id']}/runs/{run_id}", headers=stranger)
    ).status_code == 404
    assert (await control.client.get("/v1/sources", headers=stranger)).json() == []


async def test_files_paused_by_a_parser_switch_can_run_again(control: Any, org: dict[str, Any]) -> None:
    """ADR-0040: PARSER_DISABLED keeps the stored file; once the family is back on, the customer runs it again."""
    upload_id, run_id = await receive(control, org, "ledger.pdf")
    await finish(control, upload_id, run_id, "quarantined", "PARSER_DISABLED")
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    run = (await control.client.get(f"/v1/sources/{src['id']}/runs/{run_id}", headers=org["headers"])).json()
    assert run["reason"] == "PARSER_DISABLED" and run["retryable"] is True
    r = await control.client.post(f"/v1/sources/{src['id']}/runs/{run_id}/retry", headers=org["headers"])
    assert r.status_code == 202, r.text


# ------------------------------------------------------------------------------------- M-03 (staff)
async def test_staff_see_sources_and_runs_without_names(control: Any, org: dict[str, Any]) -> None:
    """ADR-0040: the tenant detail shows the tenant's numbers and codes, never source or file names."""
    ok_upload, ok_run = await receive(control, org, "Ramesh salary register.xlsx", size=2048)
    await finish(control, ok_upload, ok_run, "ingested", stats=PARSED)
    bad_upload, bad_run = await receive(control, org, "Priya personal.csv")
    await finish(control, bad_upload, bad_run, "quarantined", "PARSER_DISABLED")
    [src] = (await control.client.get("/v1/sources", headers=org["headers"])).json()
    await control.client.patch(
        f"/v1/sources/{src['id']}", json={"name": "Anita's shop files"}, headers=org["headers"]
    )

    hs = control.auth(control.tokens.staff("staff-m03", ["staff_support"]))
    r = await control.client.get(f"/v1/admin/tenants/{org['id']}", headers=hs)
    assert r.status_code == 200, r.text
    for name in ("Ramesh", "Priya", "Anita", ".xlsx", ".csv"):
        assert name not in r.text
    body = r.json()
    [staff_src] = body["sources"]
    assert staff_src["id"] == src["id"] and staff_src["channel"] == "upload" and "name" not in staff_src
    assert (staff_src["files"], staff_src["runs"], staff_src["rows"], staff_src["problems"]) == (2, 2, 120, 1)
    assert staff_src["last_run_status"] == "quarantined" and staff_src["last_success_at"] is not None
    newest, oldest = body["recent_runs"]
    assert (newest["id"], newest["reason"], newest["outcome"]) == (bad_run, "PARSER_DISABLED", "quarantined")
    assert (oldest["id"], oldest["status"], oldest["size"]) == (ok_run, "succeeded", 2048)
    assert (oldest["format"], oldest["parser"], oldest["rows"], oldest["datasets"]) == (
        "xlsx",
        "spreadsheet",
        120,
        2,
    )
    assert oldest["channel"] == "upload" and oldest["attempt"] == 1 and oldest["trigger"] == "upload"
    assert not {"filename", "upload_id", "name", "detail"} & set(newest)

    _, other = await control.signup("Empty Traders", "IN")
    empty = (await control.client.get(f"/v1/admin/tenants/{other['id']}", headers=hs)).json()
    assert empty["sources"] == [] and empty["recent_runs"] == []
    async with control.state.db.platform_tx() as s:
        viewed = await s.scalar(
            select(AuditEvent.id).where(
                AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == "staff.tenant.viewed"
            )
        )
    assert viewed is not None  # the existing audited view covers the new tables
