"""M-07's API (P2-T13d2, ADR-0077): the CBM this release carries, its templates and Mapping Memory as counts, for
staff, on a real Control DB. Other tests write Mapping Memory too, so a test counts what it wrote under a field of its
own and checks that no header ever leaves."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from control_api.db import Database
from control_api.memory import DIMENSIONS, MappingMemory, Remembered
from control_api.models import TenantDb
from dcs_cbm.migrate import CBM_VERSION, HEAD_REVISION

pytestmark = pytest.mark.integration

MODEL = "BAAI/bge-small-en-v1.5@m07"


def staff(control: Any, role: str = "staff_support", *, mfa: bool = True) -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-m07", [role], mfa=mfa))
    return headers


def remembered(entity: str, field: str, column: str, i: int) -> Remembered:
    vector = [1.0 if d == i else 0.0 for d in range(DIMENSIONS)]
    return Remembered(entity, field, column, None, {"type": "text"}, vector)


async def test_staff_see_the_cbm_its_versions_and_the_templates(control: Any) -> None:
    r = await control.client.get("/v1/admin/model", headers=staff(control))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["model_version"], body["schema_version"], body["schema_revision"]) == (
        "1.0",
        CBM_VERSION,
        HEAD_REVISION,
    )
    assert body["revisions"][-1] == {"revision": HEAD_REVISION, "cbm_version": CBM_VERSION}
    assert body["revisions"][0] == {"revision": "0001", "cbm_version": "0.0"}
    entities = {e["name"]: e for e in body["entities"]}
    assert len(entities) == 71 and entities["membership"]["domain"] == "operations"
    assert entities["identifier"]["sensitive"] == 1  # the one secret field: encrypted per field (ADR-0069)
    assert all(e["fields"] >= e["needed"] for e in entities.values())
    templates = {t["name"]: t for t in body["templates"]}
    assert set(templates) >= {"tally_vouchers", "tally_ledger_entries", "invoice_register", "customer_list"}
    assert templates["customer_list"]["children"] == ["address", "identifier"]
    assert templates["tally_vouchers"]["parser"] == "tally"

    async with control.state.db.platform_tx() as s:
        ready = await s.scalar(select(func.count()).select_from(TenantDb).where(TenantDb.status == "ready"))
    assert sum(v["tenants"] for v in body["tenants_by_version"]) == ready


async def test_mapping_memory_is_counted_by_field_never_shown(control: Any, cluster: Any) -> None:
    field = f"m07_{uuid.uuid4().hex[:8]}"  # a field of this test's own, so other tests' rows do not change its counts
    orgs = []
    for name in ("M-07 Memory A", "M-07 Memory B"):
        _, org = await control.signup(name, "IN")
        orgs.append(uuid.UUID(org["id"]))
    db = Database(cluster.control("dcs_control_mapping"), pool_size=1)
    try:
        memory = MappingMemory(db)
        await memory.remember(
            orgs[0], uuid.uuid4(), [remembered("party", field, "Secret Header A", 0)], model=MODEL
        )
        await memory.remember(
            orgs[0], uuid.uuid4(), [remembered("party", field, "Secret Header B", 1)], model=MODEL
        )
        await memory.remember(
            orgs[1], uuid.uuid4(), [remembered("party", field, "Secret Header C", 2)], model=MODEL
        )
    finally:
        await db.dispose()

    r = await control.client.get("/v1/admin/model", headers=staff(control))
    assert r.status_code == 200 and "Secret Header" not in r.text  # headers are the organisations' own
    memory_stats = r.json()["memory"]
    assert (
        memory_stats["fields"] >= 3 and memory_stats["organisations"] >= 2 and memory_stats["versions"] >= 3
    )
    assert MODEL in memory_stats["models"] and memory_stats["last_at"] is not None
    assert memory_stats["shared_min_orgs"] == 3  # the panel's default
    mine = [f for f in memory_stats["top_fields"] if f["field"] == field]
    if mine:  # the list holds the 30 most agreed fields; ours may rank below others' in a long run
        assert mine == [{"entity": "party", "field": field, "rows": 3, "organisations": 2}]


async def test_one_entitys_fields(control: Any) -> None:
    r = await control.client.get("/v1/admin/model/entities/membership", headers=staff(control))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["label"], body["kind"]) == ("Membership", "dimension")
    fields = {f["name"]: f for f in body["fields"]}
    assert fields["party_id"]["ref"] == "party" and fields["party_id"]["columns"] == ["party_id"]
    assert [f["name"] for f in body["common_fields"]][:1] == ["src_created_at"]
    assert (
        await control.client.get("/v1/admin/model/entities/nope", headers=staff(control))
    ).status_code == 404
    bad = await control.client.get("/v1/admin/model/entities/Bad-Name", headers=staff(control))
    assert bad.status_code == 422


async def test_only_staff_who_read_tenants_and_with_mfa(control: Any) -> None:
    token, _ = await control.signup("M-07 Customer", "IN")
    for path in ("/v1/admin/model", "/v1/admin/model/entities/party"):
        assert (await control.client.get(path, headers=control.auth(token))).status_code == 403
        assert (await control.client.get(path, headers=staff(control, mfa=False))).status_code == 403
