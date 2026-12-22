"""The connector catalog in the Control DB (P4-T2a, ADR-0128): a deploy's load writes what changed and never the
operator's switch, keeps an entry the release dropped (hidden), and ``GET /v1/catalog`` finds systems by their names,
a misspelling, an alias, a category or what their API reaches, among those offered; one entry whole by its ID."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text

from control_api.bootstrap import CONTROL_DB
from control_api.catalog import Entry, Loaded, canonical, load
from control_api.testing import seed_connector

pytestmark = pytest.mark.integration

SHIPPED = "quokkas"
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": SHIPPED,
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {
            "name": "invoices",
            "title": "Invoices",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        }
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


def entry(id_: str, name: str, **extra: Any) -> Entry:
    api = {"coverage": "PARTIAL", "connector": None, "auth": ["api_key"], "objects": []} | extra.pop(
        "api", {}
    )
    doc = {
        "id": id_,
        "display_name": name,
        "vendor_url": f"https://{id_}.example",
        "categories": ["accounting"],
        "deployment": "cloud",
        "channels": {"api": api},
        "verified_source": None,
        "verified_at": None,
    } | extra
    return Entry(doc, hashlib.sha256(canonical(doc)).hexdigest())


@asynccontextmanager
async def owner(cluster: Any) -> AsyncIterator[Any]:
    """The owner's login, as ``control_api.bootstrap`` loads the catalog at a deploy."""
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
    token, o = await control.signup("Catalog Readers", "IN")
    return {"id": o["id"], "headers": control.auth(token, o["id"])}


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:8]


async def listed(control: Any, org: dict[str, Any], **params: Any) -> list[dict[str, Any]]:
    r = await control.client.get("/v1/catalog", params=params, headers=org["headers"])
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def test_a_deploy_loads_the_releases_catalog(control: Any, org: dict[str, Any]) -> None:
    """The cluster was bootstrapped as a deploy is: the seeds under ``catalog/`` are there."""
    found = await listed(control, org, q="razorpay")
    assert found[0]["id"] == "razorpay" and found[0]["coverage"] == "FULL" and found[0]["verified"] is True
    r = await control.client.get("/v1/catalog/hubspot", headers=org["headers"])
    assert r.status_code == 200, r.text
    hubspot = r.json()
    assert hubspot["categories"] == ["crm", "marketing"] and hubspot["api"]["auth"] == ["oauth2"]
    assert "contacts" in hubspot["api"]["objects"] and hubspot["channels"] == ["api", "file"]
    assert hubspot["cbm_template"] == "hubspot" and hubspot["verified_source"].startswith(
        "https://developers.hubspot.com/"
    )


async def test_a_load_writes_what_changed_and_never_the_operators_switch(
    cluster: Any, control: Any, org: dict[str, Any], tag: str
) -> None:
    a = entry(f"qa_{tag}", f"Quokka Ledger {tag}")
    b = entry(f"qb_{tag}", f"Quokka Payroll {tag}", categories=["payroll"])
    async with owner(cluster) as conn:
        assert await load(conn, [a, b], retire_absent=False) == Loaded(2, 0, 0, 0)
        assert await load(conn, [a, b], retire_absent=False) == Loaded(0, 0, 2, 0)

    # M-04's switch (P4-T2b): the app may set it, nothing else
    async with control.state.db.platform_tx() as s:
        await s.execute(text("UPDATE connector_catalog SET enabled = false WHERE id = :id"), {"id": b.id})

    changed = entry(a.id, f"Quokka Ledger {tag}", api={"coverage": "EXPORT_ONLY", "auth": []})
    async with owner(cluster) as conn:
        assert await load(conn, [changed, b], retire_absent=False) == Loaded(0, 1, 1, 0)
    r = await control.client.get(f"/v1/catalog/{a.id}", headers=org["headers"])
    assert r.status_code == 200 and r.json()["coverage"] == "EXPORT_ONLY"
    assert (await control.client.get(f"/v1/catalog/{b.id}", headers=org["headers"])).status_code == 404
    found = [e["id"] for e in await listed(control, org, q=tag, limit=200) if e["id"] in {a.id, b.id}]
    assert found == [a.id]  # the disabled one stays off


async def test_the_app_may_not_write_what_the_seed_says(cluster: Any, control: Any, tag: str) -> None:
    a = entry(f"qr_{tag}", f"Quokka Research {tag}")
    async with owner(cluster) as conn:
        await load(conn, [a], retire_absent=False)
    with pytest.raises(Exception, match="permission denied"):
        async with control.state.db.platform_tx() as s:
            await s.execute(
                text("UPDATE connector_catalog SET coverage = 'FULL' WHERE id = :id"), {"id": a.id}
            )
    with pytest.raises(Exception, match="permission denied"):
        async with control.state.db.platform_tx() as s:
            await s.execute(text("DELETE FROM connector_catalog WHERE id = :id"), {"id": a.id})


async def test_an_entry_the_release_dropped_is_kept_and_hidden(
    cluster: Any, control: Any, org: dict[str, Any], tag: str
) -> None:
    gone = entry(f"qg_{tag}", f"Quokka Gone {tag}")
    async with owner(cluster) as conn:
        await load(conn, [gone], retire_absent=False)
        rows = await conn.fetch("SELECT spec, seed_sha256 FROM connector_catalog WHERE in_release")
        release = [Entry(_json(r["spec"]), r["seed_sha256"]) for r in rows]
        try:
            kept = [e for e in release if e.id != gone.id]
            result = await load(conn, kept, retire_absent=True)
            assert result.retired == 1 and result.unchanged == len(kept)
            assert (
                await control.client.get(f"/v1/catalog/{gone.id}", headers=org["headers"])
            ).status_code == 404
            assert await conn.fetchval("SELECT count(*) FROM connector_catalog WHERE id = $1", gone.id) == 1
        finally:
            back = await load(conn, release, retire_absent=True)
    assert back.changed == 1 and back.retired == 0  # back in the release, as it was
    assert (await control.client.get(f"/v1/catalog/{gone.id}", headers=org["headers"])).status_code == 200


def _json(value: Any) -> dict[str, Any]:
    import json

    return json.loads(value) if isinstance(value, str) else dict(value)


async def test_search_finds_names_misspellings_aliases_and_what_the_api_reaches(
    cluster: Any, control: Any, org: dict[str, Any], tag: str
) -> None:
    """Names without the test's tag, so a query reads as an owner's would; only this test's entries are compared."""
    ledger = entry(f"ql_{tag}", "Quokka Ledger", api={"objects": ["sales_invoices", "bills"]})
    payroll = entry(f"qp_{tag}", "Quokka Payroll", categories=["payroll", "hr"])
    desk = entry(f"wd_{tag}", "Wombat Desk", aliases=["Wombat Helpdesk"], categories=["support"])
    ours = {ledger.id, payroll.id, desk.id}
    async with owner(cluster) as conn:
        await load(conn, [ledger, payroll, desk], retire_absent=False)

    async def mine(**params: Any) -> list[str]:
        return [e["id"] for e in await listed(control, org, limit=200, **params) if e["id"] in ours]

    assert (await mine(q="quokka ledger"))[0] == ledger.id
    assert set(await mine(q="Quokka")) == {ledger.id, payroll.id}
    assert await mine(q="wombat helpdesk") == [desk.id]  # an alias
    assert await mine(q="wombt") == [desk.id]  # a misspelling
    assert await mine(q="sales invoices") == [ledger.id]  # what its API reaches
    assert await mine(q="zzqxj") == []
    assert await mine(q="quokka", category="payroll") == [payroll.id]
    assert len(await listed(control, org, q="quokka", limit=1)) == 1
    browsed = await listed(control, org, category="support", limit=200)  # nothing typed: by name
    assert desk.id in {e["id"] for e in browsed} and all("support" in e["categories"] for e in browsed)


async def test_an_entry_names_its_connector_once_this_deployment_ships_it(
    cluster: Any, control: Any, org: dict[str, Any], tag: str
) -> None:
    await seed_connector(cluster, SPEC)
    shipped = entry(f"qs_{tag}", f"Quokka Shipped {tag}", api={"connector": SHIPPED, "webhooks": False})
    unshipped = entry(f"qu_{tag}", f"Quokka Unshipped {tag}", api={"connector": f"nope_{tag}"})
    async with owner(cluster) as conn:
        await load(conn, [shipped, unshipped], retire_absent=False)
    ours = {shipped.id, unshipped.id}
    found = {
        e["id"]: e["connector"] for e in await listed(control, org, q="quokka", limit=200) if e["id"] in ours
    }
    assert found == {shipped.id: SHIPPED, unshipped.id: None}
    detail = (await control.client.get(f"/v1/catalog/{shipped.id}", headers=org["headers"])).json()
    assert detail["connector"] == SHIPPED and detail["api"]["webhooks"] is False and detail["file"] is None


async def test_the_catalog_is_for_members_who_read_sources(control: Any, org: dict[str, Any]) -> None:
    for bad in ({"q": "x" * 101}, {"category": "Bad Category"}, {"limit": 0}, {"limit": 201}):
        r = await control.client.get("/v1/catalog", params=bad, headers=org["headers"])
        assert r.status_code == 422, bad
    assert (await control.client.get("/v1/catalog/No-Such", headers=org["headers"])).status_code == 422
    assert (await control.client.get("/v1/catalog/no_such_system", headers=org["headers"])).status_code == 404
    assert (await control.client.get("/v1/catalog")).status_code == 401
