"""Review item routes against a real tenant DB (P2-T8a, ADR-0063): list by status, kind and dataset with a cursor,
one item, permissions."""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import seed_dataset, seed_review

pytestmark = pytest.mark.integration

SPEC_PAYLOAD = {
    "spec_id": "5f1d8c3e-0d43-4b8e-9a51-0e1f7a9f2b11",
    "version": 1,
    "target_entity": "person",
    "confidence": 0.62,
    "reasons": ["not_auto_acceptable"],
    "failed_checks": [],
}


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """One organisation with two datasets and four review items: three open (oldest first) and one resolved."""
    token, org = await control.signup("Reviewing Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    members = await seed_dataset(registry, s3_client, org, {"member_id": ["1", "2"]}, name="Members")
    notes = await seed_dataset(registry, s3_client, org, {"zzz": ["a"]}, name="Notes")
    items = {
        "header": await seed_review(registry, org, members, kind="header"),
        "spec": await seed_review(registry, org, members, payload=SPEC_PAYLOAD),
        "unmapped": await seed_review(
            registry, org, notes, kind="dataset_unmapped", payload={"reasons": ["no column names a field"]}
        ),
        "resolved": await seed_review(registry, org, members, status="resolved"),
    }
    return {"token": token, "org": org, "members": members, "notes": notes, "items": items}


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def test_open_items_newest_first_with_a_cursor(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    items, h = workspace["items"], owner(control, workspace)
    r = await data.client.get("/v1/reviews", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["id"] for i in body["items"]] == [items["unmapped"], items["spec"], items["header"]]
    assert body["next_cursor"] is None
    spec = body["items"][1]
    assert spec == {
        "id": items["spec"],
        "kind": "mapping_spec",
        "status": "open",
        "dataset_id": workspace["members"].dataset_id,
        "dataset_name": "Members",
        "batch_id": None,
        "payload": SPEC_PAYLOAD,
        "created_at": spec["created_at"],
        "resolved_at": None,
        "resolved_by": None,
    }
    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        page = (await data.client.get("/v1/reviews", params=params, headers=h)).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [items["unmapped"], items["spec"], items["header"]]


async def test_items_filter_by_status_kind_and_dataset(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    items, h = workspace["items"], owner(control, workspace)

    async def ids(**params: Any) -> list[str]:
        r = await data.client.get("/v1/reviews", params=params, headers=h)
        assert r.status_code == 200, r.text
        return [i["id"] for i in r.json()["items"]]

    assert await ids(status="resolved") == [items["resolved"]]
    assert await ids(kind="mapping_spec") == [items["spec"]]
    assert await ids(dataset_id=workspace["notes"].dataset_id) == [items["unmapped"]]
    assert await ids(status="dismissed") == []
    bad = await data.client.get("/v1/reviews", params={"status": "closed"}, headers=h)
    assert bad.status_code == 422
    cursor = await data.client.get("/v1/reviews", params={"cursor": "not-ours"}, headers=h)
    assert cursor.status_code == 400 and cursor.json()["type"].endswith("bad-cursor")


async def test_one_item_and_an_unknown_one(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    items, h = workspace["items"], owner(control, workspace)
    r = await data.client.get(f"/v1/reviews/{items['unmapped']}", headers=h)
    assert r.status_code == 200, r.text
    assert (r.json()["kind"], r.json()["dataset_name"], r.json()["payload"]) == (
        "dataset_unmapped",
        "Notes",
        {"reasons": ["no column names a field"]},
    )
    resolved = (await data.client.get(f"/v1/reviews/{items['resolved']}", headers=h)).json()
    assert resolved["status"] == "resolved" and resolved["resolved_at"] is not None
    assert (await data.client.get(f"/v1/reviews/{uuid.uuid4()}", headers=h)).status_code == 404
    assert (await data.client.get("/v1/reviews/not-a-uuid", headers=h)).status_code == 422


@pytest.mark.parametrize("role", ["viewer", "billing"])
async def test_roles_without_studio_read_are_refused(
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
    for path in ("/v1/reviews", f"/v1/reviews/{workspace['items']['spec']}"):
        r = await data.client.get(path, headers=h)
        assert r.status_code == 403, f"{role} {path} → {r.status_code}"
