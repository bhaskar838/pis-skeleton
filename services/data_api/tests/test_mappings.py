"""Mapping Spec version routes against a real tenant DB (P2-T13b1, ADR-0071): the list by status and dataset with a
cursor, one dataset's Workbench (its columns, versions, the live one and one in full), permissions; a live dry run's
preview, for the person who asked only (P2-T13b2b, ADR-0073)."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import SeededDataset, seed_dataset
from dcs_common.tenant import TenantContext

pytestmark = pytest.mark.integration

PERSON = "user:7c1e6a52-3f0e-4d43-9a1b-2b5f0c1d9e77"
START = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)
DRY_RUN = {"passed": True, "rows": 2, "entities": {"person": {"written": 2, "quarantined": 0}}}


async def put_version(
    registry: Any,
    org: dict[str, Any],
    dataset: SeededDataset,
    version: int,
    status: str,
    *,
    minute: int,
    proposer: str = "rules:seeded@1",
    extra: dict[str, Any] | None = None,
    dry_run: dict[str, Any] | None = None,
    auto_acceptable: bool = False,
) -> str:
    """One version of ``dataset``'s mapping as ``<tenant>_rw``, created ``minute`` minutes after START."""
    spec, decided = uuid.uuid4(), status in ("ACCEPTED", "REJECTED", "SUPERSEDED")
    doc = {
        "mapping_spec_version": "2.0",
        "dataset_id": dataset.dataset_id,
        "target_entity": "person",
        "version": version,
        "status": status,
        "source_pk": 'col("member_id")',
        "fields": {"full_name": {"expr": 'trim(col("name"))', "confidence": 0.95}},
        "provenance": {"proposer": proposer},
    } | (extra or {})
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    async with registry.tenant_db(ctx) as conn:
        await conn.execute(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, auto_acceptable, dry_run, created_at, decided_at, decided_by) "
            "VALUES ($1, $2, $3, $4, 'person', $5::jsonb, 'seeded', $6, $7, $8::jsonb, $9, $10, $11)",
            spec,
            uuid.UUID(dataset.dataset_id),
            version,
            status,
            json.dumps(doc),
            proposer,
            auto_acceptable,
            json.dumps(dry_run) if dry_run is not None else None,
            START + dt.timedelta(minutes=minute),
            START + dt.timedelta(minutes=minute + 1) if decided else None,
            PERSON if decided else None,
        )
    return str(spec)


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """One organisation: Members with three versions (superseded, accepted, a newer draft), Notes with a draft, and
    Empty with none."""
    token, org = await control.signup("Mapping Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    members = await seed_dataset(
        registry,
        s3_client,
        org,
        {"member_id": ["1", "2"], "name": [" Asha ", "Ravi"], "joined": ["01/02/2024", "03/04/2024"]},
        name="Members",
    )
    notes = await seed_dataset(registry, s3_client, org, {"zzz": ["a"]}, name="Notes")
    empty = await seed_dataset(registry, s3_client, org, {"x": ["1"]}, name="Empty")
    versions = {
        "v1": await put_version(registry, org, members, 1, "SUPERSEDED", minute=0),
        "v2": await put_version(
            registry,
            org,
            members,
            2,
            "ACCEPTED",
            minute=10,
            proposer="llm:zai.glm-5@map_dataset@v1",
            extra={"also_creates": ["membership"], "confidence": 0.91},
            dry_run=DRY_RUN,
        ),
        "v3": await put_version(
            registry,
            org,
            members,
            3,
            "DRAFT",
            minute=20,
            proposer=PERSON,
            extra={"confidence": 0.62},
            dry_run={"passed": False, "rows": 2, "failed": ["key_unique"]},
        ),
        "notes": await put_version(registry, org, notes, 1, "DRAFT", minute=30, auto_acceptable=True),
    }
    return {
        "token": token,
        "org": org,
        "members": members,
        "notes": notes,
        "empty": empty,
        "versions": versions,
        "registry": registry,
    }


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def test_versions_newest_first_with_a_cursor(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    v, h = workspace["versions"], owner(control, workspace)
    r = await data.client.get("/v1/mappings", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["id"] for i in body["items"]] == [v["notes"], v["v3"], v["v2"], v["v1"]]
    assert body["next_cursor"] is None
    accepted = body["items"][2]
    assert accepted == {
        "id": v["v2"],
        "dataset_id": workspace["members"].dataset_id,
        "dataset_name": "Members",
        "version": 2,
        "status": "ACCEPTED",
        "target_entity": "person",
        "also_creates": ["membership"],
        "confidence": 0.91,
        "proposed_by": "llm:zai.glm-5@map_dataset@v1",
        "auto_acceptable": False,
        "dry_run_passed": True,
        "created_at": accepted["created_at"],
        "decided_at": accepted["decided_at"],
        "decided_by": PERSON,
    }
    assert dt.datetime.fromisoformat(accepted["created_at"]) == START + dt.timedelta(minutes=10)
    first = body["items"][3]
    assert (first["also_creates"], first["confidence"], first["dry_run_passed"]) == ([], None, None)
    assert body["items"][0]["auto_acceptable"] is True and body["items"][1]["dry_run_passed"] is False
    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        page = (await data.client.get("/v1/mappings", params=params, headers=h)).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [v["notes"], v["v3"], v["v2"], v["v1"]]


async def test_versions_filter_by_status_and_dataset(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    v, h = workspace["versions"], owner(control, workspace)

    async def ids(**params: Any) -> list[str]:
        r = await data.client.get("/v1/mappings", params=params, headers=h)
        assert r.status_code == 200, r.text
        return [i["id"] for i in r.json()["items"]]

    assert await ids(status="DRAFT") == [v["notes"], v["v3"]]
    assert await ids(status="ACCEPTED") == [v["v2"]]
    assert await ids(dataset_id=workspace["members"].dataset_id) == [v["v3"], v["v2"], v["v1"]]
    assert await ids(dataset_id=workspace["members"].dataset_id, status="SUPERSEDED") == [v["v1"]]
    assert await ids(dataset_id=workspace["empty"].dataset_id) == []
    assert await ids(status="REJECTED") == []
    bad = await data.client.get("/v1/mappings", params={"status": "LIVE"}, headers=h)
    assert bad.status_code == 422
    cursor = await data.client.get("/v1/mappings", params={"cursor": "not-ours"}, headers=h)
    assert cursor.status_code == 400 and cursor.json()["type"].endswith("bad-cursor")
    too_many = await data.client.get("/v1/mappings", params={"limit": 201}, headers=h)
    assert too_many.status_code == 422


async def test_the_workbench_of_a_dataset(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    v, h, members = workspace["versions"], owner(control, workspace), workspace["members"]
    r = await data.client.get(f"/v1/mappings/{members.dataset_id}", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    dataset = body["dataset"]
    assert (dataset["id"], dataset["name"], dataset["row_count"]) == (members.dataset_id, "Members", 2)
    assert [c["name"] for c in dataset["columns"]] == ["member_id", "name", "joined"]
    assert [x["id"] for x in body["versions"]] == [v["v3"], v["v2"], v["v1"]]
    assert body["live"] == v["v2"]
    selected = body["selected"]
    assert (selected["id"], selected["version"], selected["status"]) == (v["v3"], 3, "DRAFT")
    assert selected["spec"]["fields"] == {"full_name": {"expr": 'trim(col("name"))', "confidence": 0.95}}
    assert selected["spec"]["provenance"] == {"proposer": PERSON}
    assert selected["dry_run"] == {"passed": False, "rows": 2, "failed": ["key_unique"]}
    older = (await data.client.get(f"/v1/mappings/{members.dataset_id}?version=2", headers=h)).json()
    assert (older["selected"]["id"], older["selected"]["dry_run"]) == (v["v2"], DRY_RUN)
    assert older["selected"]["spec"]["also_creates"] == ["membership"]
    first = (await data.client.get(f"/v1/mappings/{members.dataset_id}?version=1", headers=h)).json()
    assert (first["selected"]["status"], first["selected"]["dry_run"]) == ("SUPERSEDED", None)


async def test_a_dataset_without_versions_and_unknown_ones(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, members = owner(control, workspace), workspace["members"]
    empty = (await data.client.get(f"/v1/mappings/{workspace['empty'].dataset_id}", headers=h)).json()
    assert (empty["versions"], empty["live"], empty["selected"]) == ([], None, None)
    assert [c["name"] for c in empty["dataset"]["columns"]] == ["x"]
    notes = (await data.client.get(f"/v1/mappings/{workspace['notes'].dataset_id}", headers=h)).json()
    assert notes["live"] is None and notes["selected"]["id"] == workspace["versions"]["notes"]
    assert (await data.client.get(f"/v1/mappings/{uuid.uuid4()}", headers=h)).status_code == 404
    assert (
        await data.client.get(f"/v1/mappings/{members.dataset_id}?version=9", headers=h)
    ).status_code == 404
    assert (
        await data.client.get(f"/v1/mappings/{members.dataset_id}?version=0", headers=h)
    ).status_code == 422
    assert (await data.client.get("/v1/mappings/not-a-uuid", headers=h)).status_code == 422


@pytest.mark.parametrize("role", ["viewer", "billing"])
async def test_roles_without_mapping_read_are_refused(
    control: Any, data: Any, workspace: dict[str, Any], role: str
) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{workspace['org']['id']}/invites",
        json={"email": email, "role": role},
        headers=owner(control, workspace),
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    h = control.auth(token, workspace["org"]["id"])
    members = workspace["members"].dataset_id
    for path in ("/v1/mappings", f"/v1/mappings/{members}"):
        r = await data.client.get(path, headers=h)
        assert r.status_code == 403, f"{role} {path} → {r.status_code}"
    r = await data.client.post(
        "/v1/dsl/validate", json={"dataset_id": members, "expr": 'col("name")'}, headers=h
    )
    assert r.status_code == 403, f"{role} /v1/dsl/validate → {r.status_code}"


async def put_preview(ws: dict[str, Any], who: str, *, minutes_ago: int = 0) -> str:
    """A live dry run's preview as the transform worker writes it (``<tenant>_rw``)."""
    preview, registry = uuid.uuid4(), ws["registry"]
    rows = [{"row_no": 1, "before": {"name": " Asha "}, "after": {"full_name": "Asha"}, "reasons": []}]
    async with registry.tenant_db(TenantContext(uuid.UUID(ws["org"]["id"]), ws["org"]["tenant_id"])) as conn:
        await conn.execute(
            "INSERT INTO mapping.dry_run_preview (id, dataset_id, requested_by, created_at, summary, rows) "
            "VALUES ($1, $2, $3, now() - make_interval(mins => $4), $5::jsonb, $6::jsonb)",
            preview,
            uuid.UUID(ws["members"].dataset_id),
            f"user:{who}",
            minutes_ago,
            json.dumps({"passed": True, "sample_rows": 2}),
            json.dumps(rows),
        )
    return str(preview)


async def invited(control: Any, ws: dict[str, Any], role: str) -> tuple[dict[str, str], str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{ws['org']['id']}/invites", json={"email": email, "role": role}, headers=owner(control, ws)
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    me = (await control.client.get("/v1/me", headers=control.auth(token))).json()
    return control.auth(token, ws["org"]["id"]), me["user"]["id"]


async def test_a_preview_is_for_the_person_who_asked_and_for_an_hour(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    members = workspace["members"].dataset_id
    me = (await control.client.get("/v1/me", headers=control.auth(workspace["token"]))).json()["user"]["id"]
    h = owner(control, workspace)
    mine = await put_preview(workspace, me)
    r = await data.client.get(f"/v1/mappings/{members}/previews/{mine}", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["id"], body["dataset_id"], body["summary"]) == (
        mine,
        members,
        {"passed": True, "sample_rows": 2},
    )
    assert body["rows"] == [
        {"row_no": 1, "before": {"name": " Asha "}, "after": {"full_name": "Asha"}, "reasons": []}
    ]

    manager, manager_id = await invited(control, workspace, "data_manager")
    assert (
        await data.client.get(f"/v1/mappings/{members}/previews/{mine}", headers=manager)
    ).status_code == 404
    theirs = await put_preview(workspace, manager_id)
    assert (
        await data.client.get(f"/v1/mappings/{members}/previews/{theirs}", headers=manager)
    ).status_code == 200
    assert (await data.client.get(f"/v1/mappings/{members}/previews/{theirs}", headers=h)).status_code == 404

    stale = await put_preview(workspace, me, minutes_ago=61)
    assert (await data.client.get(f"/v1/mappings/{members}/previews/{stale}", headers=h)).status_code == 404
    other = workspace["notes"].dataset_id  # the preview's own dataset only
    assert (await data.client.get(f"/v1/mappings/{other}/previews/{mine}", headers=h)).status_code == 404
    unknown = f"/v1/mappings/{members}/previews/{uuid.uuid4()}"
    assert (await data.client.get(unknown, headers=h)).status_code == 404
    viewer, _ = await invited(control, workspace, "viewer")
    assert (
        await data.client.get(f"/v1/mappings/{members}/previews/{mine}", headers=viewer)
    ).status_code == 403
