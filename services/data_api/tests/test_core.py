"""The Model explorer's routes against a real tenant DB (P2-T13a, ADR-0051): the entity index, filtered pages of live
records, a record's sources, kept fields, lineage and versions, and who may read them."""

from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import seed_core, seed_dataset
from dcs_cbm.entities import CBM

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """Three people from one members sheet (Meera since deleted in the source, Asha with an earlier version) and
    Asha's membership."""
    token, org = await control.signup("Model Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    sheet = await seed_dataset(registry, s3_client, org, {"member_id": ["M1", "M2", "M3"]}, name="Members")
    asha = uuid.uuid4()
    await seed_core(
        registry,
        org,
        "person",
        {"full_name": "Asha Rao", "email": "asha.old@example.com"},
        dataset=sheet,
        record_id=asha,
        source_pk="M1",
    )
    await seed_core(
        registry,
        org,
        "person",
        {
            "full_name": "Asha Rao",
            "email": "asha@example.com",
            "gender": "female",
            "date_of_birth": date(1990, 5, 1),
            "marketing_opt_in": True,
        },
        dataset=sheet,
        record_id=asha,
        source_pk="M1",
        attributes={"plan_note": "VIP"},
    )
    ravi = await seed_core(
        registry, org, "person", {"full_name": "Ravi Kumar", "gender": "male"}, dataset=sheet, source_pk="M2"
    )
    meera = await seed_core(
        registry, org, "person", {"full_name": "Meera Iyer"}, dataset=sheet, source_pk="M3", deleted=True
    )
    membership = await seed_core(
        registry,
        org,
        "membership",
        {"person_id": asha, "status": "active", "fee_minor": 250000, "currency": "INR", "plan_name": "Gold"},
        dataset=sheet,
        source_pk="M1",
    )
    return {
        "token": token,
        "org": org,
        "sheet": sheet,
        "asha": str(asha),
        "ravi": ravi,
        "meera": meera,
        "membership": membership,
    }


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def member(control: Any, ws: dict[str, Any], role: str) -> dict[str, str]:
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


async def people(data: Any, headers: dict[str, str], *filters: str, **params: Any) -> list[str]:
    r = await data.client.get("/v1/core/person", params={"filter": list(filters), **params}, headers=headers)
    assert r.status_code == 200, r.text
    return [item["values"]["full_name"] for item in r.json()["items"]]


async def test_the_index_lists_every_entity_with_its_live_rows(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    r = await data.client.get("/v1/core", headers=owner(control, workspace))
    assert r.status_code == 200, r.text
    body = r.json()
    assert [e["name"] for e in body["items"]] == list(CBM.tables)
    rows = {e["name"]: e["rows"] for e in body["items"]}
    assert rows == {"party": 0, "person": 2, "identifier": 0, "address": 0, "location": 0, "membership": 1}
    person = next(e for e in body["items"] if e["name"] == "person")
    assert (person["label"], person["domain"], person["kind"]) == ("Person", "party", "dimension")
    full_name = next(c for c in person["columns"] if c["name"] == "full_name")
    assert (full_name["type"], full_name["pii"], full_name["filters"]) == (
        "text",
        "pii",
        ["eq", "ne", "contains", "null", "not_null"],
    )
    assert body["common_filters"] == ["batch_id", "src_created_at", "src_updated_at", "dq_score"]
    names = {c["name"] for e in body["items"] for c in e["columns"]}
    assert not any(n.endswith(("_enc", "_hmac")) for n in names) and "secret_value_hint" in names


async def test_live_records_page_by_cursor(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h = owner(control, workspace)
    everyone = sorted([workspace["asha"], workspace["ravi"]])
    page1 = (await data.client.get("/v1/core/person", params={"limit": 1}, headers=h)).json()
    assert page1["entity"]["name"] == "person" and [i["id"] for i in page1["items"]] == everyone[:1]
    page2 = (
        await data.client.get(
            "/v1/core/person", params={"limit": 1, "cursor": page1["next_cursor"]}, headers=h
        )
    ).json()
    assert [i["id"] for i in page2["items"]] == everyone[1:] and page2["next_cursor"] is None
    asha = next(i for i in [*page1["items"], *page2["items"]] if i["id"] == workspace["asha"])
    assert asha["values"]["email"] == "asha@example.com"  # the current version
    assert asha["values"]["date_of_birth"] == "1990-05-01" and asha["is_deleted"] is False
    assert "source_refs" not in asha and "attributes" not in asha
    assert sorted(await people(data, h, include_deleted=True)) == ["Asha Rao", "Meera Iyer", "Ravi Kumar"]


async def test_filters_narrow_the_records(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h = owner(control, workspace)
    assert await people(data, h, "full_name:contains:asha") == ["Asha Rao"]
    assert await people(data, h, "gender:eq:male") == ["Ravi Kumar"]
    assert await people(data, h, "gender:ne:male") == ["Asha Rao"]
    assert await people(data, h, "email:null") == ["Ravi Kumar"]
    assert await people(data, h, "date_of_birth:lt:2000-01-01", "marketing_opt_in:eq:true") == ["Asha Rao"]
    assert await people(data, h, "full_name:contains:%") == []  # a wildcard is a character like any other
    assert sorted(await people(data, h, f"batch_id:eq:{workspace['sheet'].batch_id}")) == [
        "Asha Rao",
        "Ravi Kumar",
    ]
    fees = await data.client.get(
        "/v1/core/membership", params={"filter": ["fee_minor:ge:200000", "currency:eq:inr"]}, headers=h
    )
    [fee] = fees.json()["items"]
    assert (fee["values"]["fee_minor"], fee["values"]["currency"], fee["values"]["fx_rate_to_base"]) == (
        250000,
        "INR",
        None,
    )
    assert fee["values"]["person_id"] == workspace["asha"]


@pytest.mark.parametrize(
    ("params", "slug"),
    [
        ({"filter": "gender:eq:robot"}, "bad-filter"),
        ({"filter": "valid_from:eq:2026-01-01"}, "bad-filter"),
        ({"filter": "full_name"}, "bad-filter"),
        ({"cursor": "not-a-cursor"}, "bad-cursor"),
    ],
)
async def test_requests_the_api_cannot_read(
    control: Any, data: Any, workspace: dict[str, Any], params: dict[str, str], slug: str
) -> None:
    r = await data.client.get("/v1/core/person", params=params, headers=owner(control, workspace))
    assert r.status_code == 400 and r.json()["type"].endswith(slug), r.text


async def test_a_record_shows_its_sources_kept_fields_lineage_and_versions(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    sheet = workspace["sheet"]
    r = await data.client.get(f"/v1/core/person/{workspace['asha']}", headers=owner(control, workspace))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["entity"]["label"] == "Person"
    assert [c["name"] for c in body["entity"]["columns"]] == list(body["values"])
    assert (body["entity"]["name"], body["id"], body["values"]["email"]) == (
        "person",
        workspace["asha"],
        "asha@example.com",
    )
    assert body["attributes"] == {"plan_note": "VIP"}
    assert body["source_refs"] == [
        {
            "source_id": sheet.source_id,
            "stream": sheet.stream,
            "source_pk": "M1",
            "dataset_id": sheet.dataset_id,
        }
    ]
    assert (body["batch_id"], body["tps_version"], body["is_deleted"]) == (sheet.batch_id, "tps-test", False)
    current, earlier = body["versions"]
    assert current["is_current"] and current["valid_to"] is None
    assert not earlier["is_current"] and earlier["valid_to"] == current["valid_from"]
    assert all(not k.endswith(("_enc", "_hmac")) for k in body["values"])


async def test_a_record_deleted_in_the_source_is_still_shown(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    r = await data.client.get(f"/v1/core/person/{workspace['meera']}", headers=owner(control, workspace))
    assert r.status_code == 200 and r.json()["is_deleted"] is True


@pytest.mark.parametrize(
    "path",
    [
        "/v1/core/invoice_line",  # not a CBM entity (yet)
        "/v1/core/pg_class",
        "/v1/core/person/{membership}",  # a record of another entity
        f"/v1/core/person/{uuid.uuid4()}",
        "/v1/core/membership/{asha}",
    ],
)
async def test_unknown_entities_and_records(
    control: Any, data: Any, workspace: dict[str, Any], path: str
) -> None:
    r = await data.client.get(path.format(**workspace), headers=owner(control, workspace))
    assert r.status_code == 404, r.text


async def test_who_may_read_the_model(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    analyst = await member(control, workspace, "analyst")
    assert (await data.client.get("/v1/core", headers=analyst)).status_code == 200
    viewer = await member(control, workspace, "viewer")
    for path in ("/v1/core", "/v1/core/person", f"/v1/core/person/{workspace['asha']}"):
        r = await data.client.get(path, headers=viewer)
        assert r.status_code == 403 and r.json()["permission"] == "studio:read", path
