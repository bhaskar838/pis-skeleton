"""Dataset routes against a real tenant DB and S3 (P1-T11b): list, detail, rows by cursor, profile, permissions."""

from __future__ import annotations

import re
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import SeededDataset, seed_dataset

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """One organisation with two datasets: a profiled one over two parts and several row groups, and a newer one
    that is not profiled yet."""
    token, org = await control.signup("Explorer Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    members = await seed_dataset(
        registry,
        s3_client,
        org,
        {
            "member_id": [str(i) for i in range(1, 13)],
            "joined": [f"{i:02d}/01/2024" for i in range(1, 13)],
            "city": ["Pune", None, "Delhi", "", "Goa", "Pune", "Agra", "Pune", "Goa", "Pune", None, "Kochi"],
        },
        name="Members",
        originals=["Member ID", "Joined", None],
        warnings=["2 row(s) above the table moved to cells outside tables"],
        rows_per_part=5,
        row_group_rows=2,
    )
    pending = await seed_dataset(registry, s3_client, org, {"sku": ["A-1"]}, name="Stock", profile=False)
    return {"token": token, "org": org, "members": members, "pending": pending, "registry": registry}


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def member(control: Any, ws: dict[str, Any], role: str) -> dict[str, str]:
    """A member of the workspace with ``role`` (invited and accepted)."""
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{ws['org']['id']}/invites", json={"email": email, "role": role}, headers=owner(control, ws)
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    accepted = await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    assert accepted.status_code == 200, accepted.text
    headers: dict[str, str] = control.auth(token, ws["org"]["id"])
    return headers


async def test_datasets_are_listed_newest_first_with_a_cursor(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h = owner(control, workspace)
    members, pending = workspace["members"], workspace["pending"]
    everything = (await data.client.get("/v1/datasets", headers=h)).json()
    assert [d["id"] for d in everything["items"]] == [pending.dataset_id, members.dataset_id]
    assert everything["next_cursor"] is None
    first = everything["items"][1]
    assert (first["name"], first["stream"], first["row_count"], first["column_count"]) == (
        "Members",
        "t001_members",
        12,
        3,
    )
    assert (first["parser"], first["status"], first["batch_id"]) == (
        "delimited/1",
        "profiled",
        members.batch_id,
    )
    assert everything["items"][0]["status"] == "registered"
    assert "bronze_uri" not in everything["items"][0]

    page1 = (await data.client.get("/v1/datasets", params={"limit": 1}, headers=h)).json()
    assert [d["id"] for d in page1["items"]] == [pending.dataset_id] and page1["next_cursor"]
    page2 = (
        await data.client.get("/v1/datasets", params={"limit": 1, "cursor": page1["next_cursor"]}, headers=h)
    ).json()
    assert [d["id"] for d in page2["items"]] == [members.dataset_id] and page2["next_cursor"] is None

    by_batch = (
        await data.client.get("/v1/datasets", params={"batch_id": members.batch_id}, headers=h)
    ).json()
    assert [d["id"] for d in by_batch["items"]] == [members.dataset_id]
    by_source = (
        await data.client.get("/v1/datasets", params={"source_id": pending.source_id}, headers=h)
    ).json()
    assert [d["id"] for d in by_source["items"]] == [pending.dataset_id]
    bad = await data.client.get("/v1/datasets", params={"cursor": "not-a-cursor"}, headers=h)
    assert bad.status_code == 400 and bad.json()["type"].endswith("bad-cursor")


async def test_a_dataset_shows_its_columns_origin_and_warnings(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    members: SeededDataset = workspace["members"]
    r = await data.client.get(f"/v1/datasets/{members.dataset_id}", headers=owner(control, workspace))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["columns"] == [
        {"name": "member_id", "original": "Member ID", "type": "string"},
        {"name": "joined", "original": "Joined", "type": "string"},
        {"name": "city", "original": None, "type": "string"},
    ]
    assert body["warnings"] == ["2 row(s) above the table moved to cells outside tables"]
    assert body["source_locator"] == {"file": "members.csv"}
    assert (body["channel"], body["bronze_version"]) == ("FILE", "1")
    assert "bronze_uri" not in body and "tenants/" not in r.text


async def test_rows_page_by_row_number_across_parts_and_row_groups(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    members: SeededDataset = workspace["members"]
    h, seen, cursor, pages = owner(control, workspace), [], 0, 0
    while cursor is not None:
        r = await data.client.get(
            f"/v1/datasets/{members.dataset_id}/rows", params={"cursor": cursor, "limit": 4}, headers=h
        )
        assert r.status_code == 200, r.text
        page = r.json()
        assert page["columns"] == ["member_id", "joined", "city"] and page["total"] == 12
        seen += page["rows"]
        cursor, pages = page["next_cursor"], pages + 1
    assert pages == 3
    assert [row["row_number"] for row in seen] == list(range(1, 13))
    assert seen[0] == {"row_number": 1, "locator": "line=2", "values": ["1", "01/01/2024", "Pune"]}
    assert seen[1]["values"] == ["2", "02/01/2024", None]
    assert seen[3]["values"][2] == ""  # values as received: an empty cell stays empty, not missing

    middle = (
        await data.client.get(
            f"/v1/datasets/{members.dataset_id}/rows", params={"cursor": 6, "limit": 3}, headers=h
        )
    ).json()
    assert [row["row_number"] for row in middle["rows"]] == [7, 8, 9] and middle["next_cursor"] == 9
    past = (
        await data.client.get(f"/v1/datasets/{members.dataset_id}/rows", params={"cursor": 12}, headers=h)
    ).json()
    assert past["rows"] == [] and past["next_cursor"] is None
    too_many = await data.client.get(
        f"/v1/datasets/{members.dataset_id}/rows", params={"limit": 1001}, headers=h
    )
    assert too_many.status_code == 422


async def test_profiles_are_served_once_ready(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h = owner(control, workspace)
    members, pending = workspace["members"], workspace["pending"]
    ready = (await data.client.get(f"/v1/datasets/{members.dataset_id}/profile", headers=h)).json()
    assert (ready["status"], ready["row_count"], ready["scanned_rows"], ready["sampled"]) == (
        "profiled",
        12,
        12,
        False,
    )
    assert ready["profiler_version"] and ready["profiled_at"]
    types = {c["name"]: (c["inferred_type"], c["null_count"]) for c in ready["columns"]}
    assert types == {"member_id": ("integer", 0), "joined": ("date", 0), "city": ("text", 3)}
    joined = next(c for c in ready["columns"] if c["name"] == "joined")
    assert joined["stats"]["format"] == "%d/%m/%Y" and joined["original_name"] == "Joined"
    assert ready["keys"] == [{"columns": ["member_id"], "uniqueness": 1.0}]
    history = ready["temporal"]
    assert (history["event_time"], history["first"], history["last"], history["span_days"]) == (
        "joined",
        "2024-01-01",
        "2024-01-12",
        11,
    )
    assert history["granularity"] == "day" and history["update_time"] is None
    waiting = (await data.client.get(f"/v1/datasets/{pending.dataset_id}/profile", headers=h)).json()
    assert waiting == {
        "dataset_id": pending.dataset_id,
        "status": "pending",
        "row_count": 1,
        "scanned_rows": None,
        "sampled": None,
        "profiler_version": None,
        "profiled_at": None,
        "columns": [],
        "keys": [],
        "temporal": None,
        "links": [],
    }


async def test_profiles_name_their_links_both_ways(
    control: Any, data: Any, s3_client: Any, workspace: dict[str, Any]
) -> None:
    """Inclusion dependencies (ADR-0054): the orders' codes are the customers' key."""
    token, org = await control.signup("Linked Co", "IN")
    registry = workspace["registry"]
    codes: list[str | None] = [f"C{i:03d}" for i in range(10)]
    customers = await seed_dataset(
        registry, s3_client, org, {"code": codes}, name="Customers", originals=["Customer Code"]
    )
    orders = await seed_dataset(
        registry,
        s3_client,
        org,
        {"order_no": [f"SO-{i}" for i in range(12)], "cust_code": [codes[i % 6] for i in range(12)]},
        name="Orders",
        originals=["Order No", "Cust Code"],
    )
    h = control.auth(token, org["id"])
    referring = (await data.client.get(f"/v1/datasets/{orders.dataset_id}/profile", headers=h)).json()
    assert referring["links"] == [
        {
            "direction": "references",
            "column": "cust_code",
            "other_dataset_id": customers.dataset_id,
            "other_dataset_name": "Customers",
            "other_column": "code",
            "other_column_label": "Customer Code",
            "containment": 1.0,
        }
    ]
    referred = (await data.client.get(f"/v1/datasets/{customers.dataset_id}/profile", headers=h)).json()
    assert [(x["direction"], x["column"], x["other_column_label"]) for x in referred["links"]] == [
        ("referenced_by", "code", "Cust Code")
    ]


@pytest.mark.parametrize("role", ["viewer", "billing"])
async def test_roles_without_studio_read_are_refused(
    control: Any, data: Any, workspace: dict[str, Any], role: str
) -> None:
    h = await member(control, workspace, role)
    ident = workspace["members"].dataset_id
    for path in (
        "/v1/datasets",
        f"/v1/datasets/{ident}",
        f"/v1/datasets/{ident}/rows",
        f"/v1/datasets/{ident}/profile",
    ):
        r = await data.client.get(path, headers=h)
        assert r.status_code == 403, f"{role} {path} → {r.status_code}"


async def test_an_analyst_can_read_datasets(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h = await member(control, workspace, "analyst")
    r = await data.client.get(f"/v1/datasets/{workspace['members'].dataset_id}/rows", headers=h)
    assert r.status_code == 200 and r.json()["total"] == 12


async def test_unknown_unreadable_or_unreachable_rows(
    control: Any, data: Any, s3_client: Any, workspace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = owner(control, workspace)
    unknown = "01900000-0000-7000-8000-000000000000"
    for path in (
        f"/v1/datasets/{unknown}",
        f"/v1/datasets/{unknown}/rows",
        f"/v1/datasets/{unknown}/profile",
    ):
        assert (await data.client.get(path, headers=h)).status_code == 404
    assert (await data.client.get("/v1/datasets/not-a-uuid", headers=h)).status_code == 422

    gone = await seed_dataset(workspace["registry"], s3_client, workspace["org"], {"x": ["1"]}, profile=False)
    key = gone.bronze_uri.split("/", 3)[3] + "part-00000.parquet"
    s3_client.delete_object(Bucket=control.settings.s3_bucket, Key=key)
    r = await data.client.get(f"/v1/datasets/{gone.dataset_id}/rows", headers=h)
    assert r.status_code == 409 and r.json()["type"].endswith("rows-unavailable")

    monkeypatch.setattr(data.state, "bronze", None)
    r = await data.client.get(f"/v1/datasets/{workspace['members'].dataset_id}/rows", headers=h)
    assert r.status_code == 503
