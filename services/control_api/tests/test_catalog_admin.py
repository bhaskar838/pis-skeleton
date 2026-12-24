"""M-04, the connector registry (P4-T2b, ADR-0132), on a real Control DB: staff read every entry with its evidence,
versions and health, change the operator's values only (audited, and a reload keeps them), and triage the names
organisations typed: a merged name becomes the entry's alias for the next owner who types it."""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select, text

from control_api.bootstrap import CONTROL_DB
from control_api.catalog import Entry, canonical, load
from control_api.models import AuditEvent, CatalogCandidate, SyncRun
from control_api.testing import seed_connector

pytestmark = pytest.mark.integration

SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "wombat",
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
    "rate_limit": {"strategy": "fixed", "default_rps": 4, "scope": "credential"},
}


def entry(id_: str, name: str, *, connector: str | None = None, aliases: list[str] | None = None) -> Entry:
    doc = {
        "id": id_,
        "display_name": name,
        "vendor_url": f"https://{id_}.example",
        "aliases": aliases or [],
        "categories": ["accounting"],
        "deployment": "cloud",
        "channels": {
            "api": {"coverage": "PARTIAL", "connector": connector, "auth": ["api_key"], "objects": []}
        },
        "verified_source": None,
        "verified_at": None,
    }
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


def staff(control: Any, role: str = "staff_ops") -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-m04", [role], mfa=True))
    return headers


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def entries(cluster: Any, tag: str) -> dict[str, Entry]:
    """``wombat`` (its connector ships, at 4 a second) and a ledger with no connector."""
    await seed_connector(cluster, SPEC)
    shipped = entry("wombat", "Wombat Books", connector="wombat", aliases=["WB Cloud"])
    ledger = entry(f"wl_{tag}", f"Wombat Ledger {tag}")
    async with owner(cluster) as conn:
        await load(conn, [shipped, ledger], retire_absent=False)
    return {"shipped": shipped, "ledger": ledger}


async def org(control: Any, name: str) -> dict[str, Any]:
    token, o = await control.signup(name, "IN")
    return {"id": o["id"], "headers": control.auth(token, o["id"])}


async def audit_of(control: Any, action: str) -> list[dict[str, Any]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.details).where(AuditEvent.action == action).order_by(AuditEvent.id.desc())
        )
    return [d or {} for d in rows.scalars()]


async def runs(
    control: Any,
    o: dict[str, Any],
    *outcomes: tuple[str, str | None],
    connector: str = "wombat",
    channel: str = "api",
) -> None:
    """A source of ``connector`` in ``o``, and finished sync runs with those statuses and reason codes."""
    async with control.state.db.platform_tx() as s:
        source_id = uuid.uuid4()
        await s.execute(
            text(
                "INSERT INTO source (id, org_id, name, channel, catalog_id, status, config) "
                "VALUES (:id, :org, 'Wombat', :channel, :connector, 'active', '{}')"
            ),
            {"id": source_id, "org": uuid.UUID(o["id"]), "channel": channel, "connector": connector},
        )
        for status, code in outcomes:
            s.add(
                SyncRun(
                    org_id=uuid.UUID(o["id"]),
                    source_id=source_id,
                    trigger="schedule",
                    status=status,
                    finished_at=datetime.now(UTC),
                    error={"code": code} if code else None,
                )
            )


async def test_staff_read_every_entry_with_its_evidence_versions_and_health(
    control: Any, entries: dict[str, Entry], tag: str
) -> None:
    one, two = await org(control, "Wombat One"), await org(control, "Wombat Two")
    await runs(control, one, ("succeeded", None), ("failed", "unauthorized"), ("partial", "rate_limited"))
    await runs(control, two, ("failed", "unauthorized"), ("running", None))
    r = await control.client.get("/v1/admin/connectors", headers=staff(control, "staff_support"))
    assert r.status_code == 200, r.text
    by_id = {e["id"]: e for e in r.json()["items"]}
    assert {"razorpay", "hubspot", "wombat", f"wl_{tag}"} <= set(by_id)  # the release's seeds and these
    wombat = by_id["wombat"]
    assert wombat["connector"] == "wombat" and wombat["spec_rate_per_second"] == 4.0
    assert [v["version"] for v in wombat["versions"]] == ["1.0.0"] and wombat["versions"][0][
        "status"
    ] == "active"
    health = wombat["health"]
    assert (
        health["runs"] >= 4 and health["failed"] >= 2 and health["partial"] >= 1
    )  # running runs are not counted
    assert health["reasons"]["unauthorized"] >= 2 and next(iter(health["reasons"])) == "unauthorized"
    assert 0 < health["error_rate"] <= 1
    assert by_id[f"wl_{tag}"]["health"] is None and by_id[f"wl_{tag}"]["versions"] == []
    one_entry = await control.client.get(
        "/v1/admin/connectors/wombat", headers=staff(control, "staff_support")
    )
    assert one_entry.status_code == 200 and one_entry.json()["health"]["runs"] == health["runs"]
    assert (await control.client.get("/v1/admin/connectors/nope", headers=staff(control))).status_code == 404


async def test_a_database_engine_shows_its_own_connector_and_has_no_rate(cluster: Any, control: Any) -> None:
    """The release's ``postgres`` entry names an engine, not an API's connector (ADR-0154 §8)."""
    spec = importlib.resources.files("dcs_connector_postgres").joinpath("spec.json").read_text("utf-8")
    await seed_connector(cluster, json.loads(spec))
    o = await org(control, "Wombat Tables")
    await runs(
        control, o, ("failed", "tls_failed"), ("succeeded", None), connector="postgres", channel="database"
    )
    path = "/v1/admin/connectors/postgres"
    found = (await control.client.get(path, headers=staff(control, "staff_support"))).json()
    assert found["connector"] == "postgres" and found["spec_rate_per_second"] is None
    assert [v["status"] for v in found["versions"]] == ["active"]
    assert found["health"]["runs"] >= 2 and found["health"]["reasons"]["tls_failed"] >= 1
    r = await control.client.patch(path, json={"rate_per_second": 1}, headers=staff(control))
    assert r.status_code == 409 and r.json()["type"].endswith("/no-connector")


async def test_staff_change_the_operators_values_only_audited_and_kept_by_a_reload(
    cluster: Any, control: Any, entries: dict[str, Entry], tag: str
) -> None:
    customer = await org(control, "Wombat Readers")
    ledger = f"wl_{tag}"
    path = f"/v1/admin/connectors/{ledger}"
    r = await control.client.patch(
        path,
        json={
            "enabled": False,
            "operator_aliases": [f"Wombat  Ledger {tag}", "Old Wombat!"],
            "operator_notes": "x",
        },
        headers=staff(control),
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["enabled"] is False and out["operator_aliases"] == [
        "old wombat"
    ]  # the seed's own name dropped
    assert out["operator_notes"] == "x" and out["operator_updated_at"] is not None
    assert (await control.client.get(f"/v1/catalog/{ledger}", headers=customer["headers"])).status_code == 404
    [changed] = (await audit_of(control, "catalog.entry_changed"))[:1]
    assert changed["changed"] == ["aliases", "enabled", "notes"] and changed["aliases"] == 1
    assert "Old Wombat" not in str(changed) and changed["notes"] != "x"

    # A reload of the same seed keeps the operator's values; the search finds the entry by its alias.
    await control.client.patch(path, json={"enabled": True}, headers=staff(control))
    async with owner(cluster) as conn:
        await load(conn, [entries["ledger"]], retire_absent=False)
    r = await control.client.get("/v1/catalog", params={"q": "old wombat"}, headers=customer["headers"])
    assert ledger in [e["id"] for e in r.json()]
    again = (await control.client.get(path, headers=staff(control))).json()
    assert again["operator_aliases"] == ["old wombat"] and again["operator_notes"] == "x"

    cleared = await control.client.patch(
        path, json={"operator_notes": None, "operator_aliases": []}, headers=staff(control)
    )
    assert cleared.json()["operator_notes"] is None and cleared.json()["operator_aliases"] == []
    nothing = await control.client.patch(path, json={}, headers=staff(control))
    assert nothing.status_code == 422


async def test_a_rate_override_must_be_lower_than_the_connectors(
    control: Any, entries: dict[str, Entry], tag: str
) -> None:
    r = await control.client.patch(
        "/v1/admin/connectors/wombat", json={"rate_per_second": 4}, headers=staff(control)
    )
    assert r.status_code == 422 and r.json()["type"].endswith("/rate-not-lower")
    r = await control.client.patch(
        "/v1/admin/connectors/wombat", json={"rate_per_second": 1.5}, headers=staff(control)
    )
    assert r.status_code == 200 and r.json()["rate_per_second"] == 1.5
    assert (await audit_of(control, "catalog.entry_changed"))[0]["rate_per_second"] == 1.5
    r = await control.client.patch(
        f"/v1/admin/connectors/wl_{tag}", json={"rate_per_second": 1}, headers=staff(control)
    )
    assert r.status_code == 409 and r.json()["type"].endswith("/no-connector")
    r = await control.client.patch(
        "/v1/admin/connectors/wombat", json={"rate_per_second": None}, headers=staff(control)
    )
    assert r.json()["rate_per_second"] is None
    bad = await control.client.patch(
        "/v1/admin/connectors/wombat", json={"rate_per_second": 0}, headers=staff(control)
    )
    assert bad.status_code == 422


async def test_only_staff_who_may_change_the_registry_change_it(
    control: Any, entries: dict[str, Entry]
) -> None:
    support = staff(control, "staff_support")
    assert (await control.client.get("/v1/admin/connectors", headers=support)).status_code == 200
    r = await control.client.patch("/v1/admin/connectors/wombat", json={"enabled": False}, headers=support)
    assert r.status_code == 403
    triage = {"name_key": "x", "action": "reject"}
    assert (
        await control.client.post("/v1/admin/catalog/candidates/triage", json=triage, headers=support)
    ).status_code == 403
    customer = await org(control, "Wombat Owners")
    assert (await control.client.get("/v1/admin/connectors", headers=customer["headers"])).status_code == 403


async def test_a_merged_name_becomes_the_entrys_alias_for_the_next_owner(
    control: Any, entries: dict[str, Entry], tag: str
) -> None:
    typed = f"Wombo Bookz {tag}"
    key = typed.lower()
    one, two, three = [await org(control, f"Wombat Shop {n}") for n in "ABC"]
    for o in (one, two):
        r = await control.client.post(
            "/v1/acquisition-plan", json={"tools": [{"name": typed}]}, headers=o["headers"]
        )
        assert r.status_code == 200, r.text

    r = await control.client.get("/v1/admin/catalog/candidates", headers=staff(control, "staff_support"))
    assert r.status_code == 200, r.text
    [found] = [c for c in r.json()["items"] if c["name_key"] == key]
    assert found["organisations"] == 2 and found["status"] == "new" and found["raw_name"] == typed

    bad = await control.client.post(
        "/v1/admin/catalog/candidates/triage",
        json={"name_key": key, "action": "merge"},
        headers=staff(control),
    )
    assert bad.status_code == 422
    r = await control.client.post(
        "/v1/admin/catalog/candidates/triage",
        json={"name_key": key, "action": "merge", "catalog_id": "wombat"},
        headers=staff(control),
    )
    assert r.status_code == 200 and r.json() == {"rows": 2}
    async with control.state.db.platform_tx() as s:
        rows = (await s.execute(select(CatalogCandidate.status, CatalogCandidate.normalized_guess).where(
            CatalogCandidate.name_key == key))).all()  # fmt: skip
    assert sorted(rows) == [("merged", "wombat"), ("merged", "wombat")]
    [triaged] = (await audit_of(control, "catalog.candidate_triaged"))[:1]
    assert triaged == {"action": "merge", "rows": 2} and tag not in str(triaged)

    # The next owner who types it gets the entry, exactly.
    r = await control.client.post(
        "/v1/acquisition-plan", json={"tools": [{"name": typed}]}, headers=three["headers"]
    )
    assert r.status_code == 200 and r.json()["items"][0]["catalog_id"] == "wombat"
    merged = await control.client.get(
        "/v1/admin/catalog/candidates", params={"status": "merged"}, headers=staff(control)
    )
    assert key in [c["name_key"] for c in merged.json()["items"]]
    assert (
        key
        in (await control.client.get("/v1/admin/connectors/wombat", headers=staff(control))).json()[
            "operator_aliases"
        ]
    )


@pytest.mark.parametrize(("action", "status"), [("research", "researching"), ("reject", "rejected")])
async def test_a_name_is_marked_for_research_or_rejected(
    control: Any, entries: dict[str, Entry], action: str, status: str
) -> None:
    typed = f"Unheard Of {uuid.uuid4().hex[:6]}"
    o = await org(control, "Unheard Co")
    await control.client.post("/v1/acquisition-plan", json={"tools": [{"name": typed}]}, headers=o["headers"])
    r = await control.client.post(
        "/v1/admin/catalog/candidates/triage",
        json={"name_key": typed.lower(), "action": action},
        headers=staff(control),
    )
    assert r.status_code == 200 and r.json() == {"rows": 1}
    listed = await control.client.get(
        "/v1/admin/catalog/candidates", params={"status": status}, headers=staff(control)
    )
    assert typed.lower() in [c["name_key"] for c in listed.json()["items"]]
    for name_key in (typed, "never typed by anyone"):  # not as the list shows it; nobody's
        r = await control.client.post(
            "/v1/admin/catalog/candidates/triage",
            json={"name_key": name_key, "action": action},
            headers=staff(control),
        )
        assert r.status_code in (404, 422)


async def test_health_counts_only_the_last_week(control: Any, entries: dict[str, Entry]) -> None:
    o = await org(control, "Old Wombat Runs")
    await runs(control, o, ("failed", "vendor_error"))
    async with control.state.db.platform_tx() as s:
        await s.execute(
            text("UPDATE sync_run SET created_at = :old WHERE org_id = :org"),
            {"old": datetime.now(UTC) - timedelta(days=8), "org": uuid.UUID(o["id"])},
        )
    r = await control.client.get("/v1/admin/connectors/wombat", headers=staff(control))
    assert "vendor_error" not in r.json()["health"]["reasons"]
