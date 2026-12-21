"""The Acquisition Plan (P4-T3a, ADR-0129): an owner's list of tools planned by §5.2's rules against the catalog in
the Control DB, a typed name taken only when it is exact and otherwise suggested, unknown names kept for triage, the
plan replaced by a new list without losing what was connected, and only for members who work with sources."""

from __future__ import annotations

import hashlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.bootstrap import CONTROL_DB
from control_api.catalog import Entry, canonical, load
from control_api.models import AcquisitionPlanItem, AuditEvent, CatalogCandidate
from control_api.testing import seed_connector

pytestmark = pytest.mark.integration

SHIPPED = "numbats"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": SHIPPED,
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {
            "name": "payments",
            "title": "Payments",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        }
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


def entry(id_: str, name: str, *, api: dict[str, Any], **extra: Any) -> Entry:
    channels = {"api": {"coverage": "NONE"} | api} | extra.pop("channels", {})
    doc = {
        "id": id_,
        "display_name": name,
        "vendor_url": f"https://{id_}.example",
        "categories": ["payments"],
        "deployment": "cloud",
        "channels": channels,
        "verified_source": None,
        "verified_at": None,
    } | extra
    return Entry(doc, hashlib.sha256(canonical(doc)).hexdigest())


@asynccontextmanager
async def owner(cluster: Any) -> AsyncIterator[Any]:
    conn = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user="dcs_control_owner",
        password=cluster.passwords["dcs_control_owner"],
        database=CONTROL_DB,
    )
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, o = await control.signup("Kesari Naturals", "IN")
    return {"token": token, "id": o["id"], "headers": control.auth(token, o["id"])}


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def catalog(cluster: Any, tag: str) -> dict[str, Entry]:
    """A connector DCS ships whose API misses payouts, and a desktop ledger with an export guide."""
    await seed_connector(cluster, SPEC)
    pay = entry(
        f"np_{tag}",
        f"Numbat Pay {tag}",
        api={"coverage": "PARTIAL", "connector": SHIPPED, "auth": ["api_key"], "gaps": ["payouts"]},
        channels={"file": {"export_guide": "guides/numbat_pay.md"}},
    )
    ledger = entry(
        f"nl_{tag}",
        f"Numbat Ledger {tag}",
        api={},
        deployment="desktop",
        channels={"file": {"export_guide": "guides/numbat_ledger.md"}},
    )
    async with owner(cluster) as conn:
        await load(conn, [pay, ledger], retire_absent=False)
    return {"pay": pay, "ledger": ledger}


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


async def planned(control: Any, org: dict[str, Any], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    r = await control.client.post("/v1/acquisition-plan", json={"tools": tools}, headers=org["headers"])
    assert r.status_code == 200, r.text
    return r.json()["items"]  # type: ignore[no-any-return]


async def candidates(control: Any, org: dict[str, Any]) -> dict[str, tuple[str | None, str]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(
                CatalogCandidate.name_key, CatalogCandidate.normalized_guess, CatalogCandidate.status
            ).where(CatalogCandidate.org_id == uuid.UUID(org["id"]))
        )
    return {key: (guess, status) for key, guess, status in rows.tuples()}


async def test_a_mixed_list_is_planned_by_the_rules(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    pay, ledger = catalog["pay"], catalog["ledger"]
    unknown, shed = uuid.uuid4().hex[:8], uuid.uuid4().hex[:8]
    started = time.monotonic()
    items = await planned(
        control,
        org,
        [
            {"name": f"Numbat Pay {tag}", "catalog_id": pay.id},
            {"name": f"NUMBAT ledger {tag}"},  # its name, exactly
            {"name": f"Numbat Ledgr {tag}"},  # close: suggested, never taken
            {"name": f"Dukaan {unknown}"},
            {"name": f"Shed Books {shed}", "deployment": "desktop"},
        ],
    )
    assert time.monotonic() - started < 5  # SPEC §5.2's budget for the whole plan
    short = [
        (i["catalog_id"], i["match"], i["channel"], i["offered"], i["options"], i["effort"]) for i in items
    ]
    assert short == [
        (pay.id, "picked", "API", "API", [], "MED"),
        (ledger.id, "name", "FILE", "FILE", ["CONCIERGE"], "MED"),
        (None, "none", "FILE", "FILE", ["BROWSER", "CONCIERGE"], "HIGH"),
        (None, "none", "FILE", "FILE", ["BROWSER", "CONCIERGE"], "HIGH"),
        (None, "none", "FILE", "FILE", ["CONCIERGE"], "HIGH"),
    ]
    api = items[0]
    assert api["coverage"] == "PARTIAL" and api["missing"] == ["payouts"] and api["complement"] == "FILE"
    assert api["connector_id"] == SHIPPED and api["guide_id"] == "guides/numbat_pay.md" and api["built"]
    assert (
        items[1]["display_name"] == f"Numbat Ledger {tag}"
        and items[1]["guide_id"] == "guides/numbat_ledger.md"
    )
    assert items[2]["suggestion"] == {
        "catalog_id": ledger.id,
        "display_name": f"Numbat Ledger {tag}",
        "by": "trigram",
    }
    assert items[3]["suggestion"] is None and items[3]["tool_label"] == f"Dukaan {unknown}"
    assert all(i["status"] == "planned" and i["source_id"] is None for i in items)

    assert await candidates(control, org) == {
        f"numbat ledgr {tag}": (ledger.id, "new"),
        f"dukaan {unknown}": (None, "new"),
        f"shed books {shed}": (None, "new"),
    }
    r = await control.client.get("/v1/acquisition-plan", headers=org["headers"])
    assert r.status_code == 200 and r.json()["items"] == items
    async with control.state.db.platform_tx() as s:
        details = (
            await s.scalars(
                select(AuditEvent.details).where(
                    AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == "acquisition_plan.updated"
                )
            )
        ).all()
    assert details == [{"tools": 5, "known": 2, "suggested": 1, "api": 1}]  # counts, never names


async def test_the_panels_score_decides_what_is_close_enough(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str, panel: Any
) -> None:
    await panel("wheels.catalog_match_percent", 95)
    [item] = await planned(control, org, [{"name": f"Numbat Ledgr {tag}"}])
    assert item["suggestion"] is None and item["catalog_id"] is None


async def test_listing_again_keeps_what_was_connected_and_each_name_once(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    pay = catalog["pay"]
    dukaan, gone, new = (f"{word} {uuid.uuid4().hex[:8]}" for word in ("Dukaan", "Gone", "New"))
    first = await planned(
        control, org, [{"name": "Numbat Pay", "catalog_id": pay.id}, {"name": dukaan}, {"name": gone}]
    )
    async with control.state.db.platform_tx() as s:  # P4-T9b's Connect, and M-04's triage
        await s.execute(
            update(AcquisitionPlanItem)
            .where(AcquisitionPlanItem.id == uuid.UUID(first[0]["id"]))
            .values(status="connected")
        )
        await s.execute(
            update(CatalogCandidate)
            .where(CatalogCandidate.org_id == uuid.UUID(org["id"]))
            .values(status="researching")
        )

    second = await planned(control, org, [{"name": dukaan.upper()}, {"name": new}])
    by_label = {i["tool_label"].lower(): i for i in second}
    assert set(by_label) == {"numbat pay", dukaan.lower(), new.lower()}  # connected stays; gone is gone
    assert by_label["numbat pay"]["status"] == "connected" and by_label["numbat pay"]["id"] == first[0]["id"]
    assert by_label[dukaan.lower()]["id"] == first[1]["id"]  # the same tool, the same row
    assert by_label[dukaan.lower()]["tool_label"] == dukaan.upper()
    found = await candidates(control, org)
    assert found[dukaan.lower()] == (None, "researching")  # once, and triage kept
    assert found[new.lower()] == (None, "new") and len(found) == 3


async def test_a_list_must_name_entries_the_catalog_offers(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry], tag: str
) -> None:
    r = await control.client.post(
        "/v1/acquisition-plan",
        json={"tools": [{"name": "Shop"}, {"name": "Nope", "catalog_id": f"nope_{tag}"}]},
        headers=org["headers"],
    )
    assert r.status_code == 422 and r.json()["errors"] == ["/tools/1/catalog_id: not in the catalog"]
    r = await control.client.post(
        "/v1/acquisition-plan", json={"tools": [{"name": "?!"}]}, headers=org["headers"]
    )
    assert r.status_code == 422 and r.json()["errors"] == ["/tools/0/name: no letters or digits"]
    assert (await control.client.get("/v1/acquisition-plan", headers=org["headers"])).json() == {"items": []}


async def test_the_plan_is_for_members_who_work_with_sources(
    control: Any, org: dict[str, Any], catalog: dict[str, Entry]
) -> None:
    tools = {"tools": [{"name": "Numbat Pay", "catalog_id": catalog["pay"].id}]}
    for role in ("analyst", "viewer"):  # no sources:read (policies.yaml)
        h = await member(control, org, role)
        assert (await control.client.get("/v1/acquisition-plan", headers=h)).status_code == 403
        assert (await control.client.post("/v1/acquisition-plan", json=tools, headers=h)).status_code == 403
    manager = await member(control, org, "data_manager")
    assert (await control.client.post("/v1/acquisition-plan", json=tools, headers=manager)).status_code == 200
    assert (
        len((await control.client.get("/v1/acquisition-plan", headers=org["headers"])).json()["items"]) == 1
    )

    other_token, other = await control.signup("Other Traders", "IN")
    stranger = control.auth(other_token, other["id"])
    assert (await control.client.get("/v1/acquisition-plan", headers=stranger)).json() == {"items": []}
    assert (await control.client.get("/v1/acquisition-plan")).status_code == 401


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
