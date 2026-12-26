"""A Postgres database reaches core and changes the assessment (P5-T7a, ADR-0155), on a real server.

No template knows an owner's own tables, so they go the way any table goes. The whole way, with nothing standing in
but Temporal and the model (the dev model, which answers the rules' draft):

* the owner connects the database through control-api, lets DCS look into it and chooses tables; the acquire worker's
  own activities store the password, look and sync behind the egress guard, as a read-only user;
* the registry registers and profiles each batch, the mapping worker maps each table with its production settings
  (similarity, calibration), the transform worker dry-runs and loads what was accepted.

What it shows: orders, invoices and payments load with no one's help, each keyed by the table's own primary key, and
the reference catalog's Revenue by Month goes from locked to offered. An order's lines load too, each of the order that
the database's own foreign key names (ADR-0193), and so do an order's customer and a payment's invoice. A customer list
the signals disagree on waits for a person, whose word reaches the orders. The next sync reads what changed, carries the
mappings and updates the same records.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from owner_database import Workers, offered, owner, synced, workers_for
from shop_database import LINES, LINKED, LOADS, TABLES, Client, corner_shop

from control_api.assessment import Status
from dcs_common.tenant import TenantContext
from dcs_connector_postgres import Postgres
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration


@pytest.fixture
def client(pg_container: Any) -> Iterator[Client]:
    with corner_shop(pg_container) as found:
        yield found


@pytest.fixture
async def workers(
    control: Any, cluster: Any, s3_client: Any, client: Client, tmp_path: Path
) -> AsyncIterator[Workers]:
    async with workers_for(Postgres, client.host, control, cluster, s3_client, tmp_path) as found:
        yield found


async def test_a_postgres_database_reaches_core_and_the_assessment_changes(
    control: Any, workers: Workers, client: Client
) -> None:
    w, o = workers, await owner(control)
    src = await o.call(
        "POST",
        "/v1/sources",
        201,
        json={
            "channel": "database",
            "connector": "postgres",
            "name": "Shop",
            "auth_type": "basic",
            "settings": {"host": client.host, "port": client.port, "database": client.database},
            "credentials": {"user": client.user, "password": client.password},
        },
    )
    url = f"/v1/sources/{src['id']}"
    assert (await o.call("POST", f"{url}/check"))["ok"] is True
    looked = (await o.call("POST", f"{url}/discover"))["tables"]
    held = {t["stream"]: t for t in looked["tables"]}
    assert sorted(held) == sorted(TABLES) and looked["left_out"] == 0
    assert held["order_items"]["key"] == ["order_id", "line_no"] and held["order_items"]["cursors"] == []
    chosen = [
        {"stream": t, "cursor": "updated_at" if "updated_at" in held[t]["cursors"] else None} for t in TABLES
    ]
    await o.call("PATCH", url, json={"tables": chosen})
    assert await offered(w, o) == Status.LOCKED

    first = await synced(w, o, src["id"])
    assert {t: first[t].rows for t in TABLES} == {
        "customers": 40,
        "invoices": 60,
        "order_items": 120,
        "orders": 60,
        "payments": 60,
    }
    assert {t for t in TABLES if first[t].status == "AUTO_ACCEPTED"} == {*LOADS, LINES}, first
    ctx = TenantContext(uuid.UUID(o.id), o.tenant)
    async with w.registry.tenant_db(ctx) as conn:
        for table, entity in LOADS.items():
            ids = await conn.fetch(f'SELECT id FROM core."{entity}"')
            assert {r["id"] for r in ids} == {
                core_id(o.tenant, entity, src["id"], table, str(n)) for n in range(1, 61)
            }, table  # the table's own key makes the record's identity
        assert (
            await conn.fetchval("SELECT sum(total_minor) FROM core.invoice") == 250_50 * 60 * 61 // 2
        )  # 250.50 a step, exact
        waiting = await conn.fetch(
            "SELECT d.stream FROM raw_registry.review_item r JOIN raw_registry.raw_dataset d ON d.id = r.dataset_id "
            "WHERE r.status = 'open' ORDER BY d.stream"
        )
        assert tuple(await conn.fetchrow(LINKED)) == (0, 60, 0, 0)
        # the order's customer has an ID already: the record's own, once a person has said what the customers are
        named = await conn.fetchval('SELECT party_id FROM core."order" WHERE number = $1', "SO-1001")
        assert named == core_id(o.tenant, "party", src["id"], "customers", "2")
    assert [r["stream"] for r in waiting] == ["customers"]
    assert await offered(w, o) in (Status.PRIMARY, Status.SECONDARY)

    client.run(
        "UPDATE payments SET status = 'captured', updated_at = timestamptz '2026-10-01 00:00:00+00' WHERE id = 7;"
        "INSERT INTO payments (id, invoice_id, amount, currency, method, status, paid_at, reference, updated_at) "
        "VALUES (61, 1, 99.99, 'INR', 'upi', 'captured', '2026-10-02', 'pay_new', '2026-10-02')"
    )
    second = await synced(w, o, src["id"])
    # the changed row, the new one and those within the lookback of the cursor; an order's lines have no cursor
    assert second["payments"].rows == 3 and second["order_items"].rows == 120
    assert {t for t in TABLES if second[t].status == "AUTO_ACCEPTED"} == {*LOADS, LINES}
    assert all(second[t].notes[0].startswith("carried from") for t in (*LOADS, LINES)), second
    async with w.registry.tenant_db(ctx) as conn:
        payments = await conn.fetch("SELECT id, status, amount_minor FROM core.payment")
        by_id = {r["id"]: r for r in payments}
        assert len(payments) == 61
        for n, amount in ((7, 175350), (61, 9999)):
            row = by_id[core_id(o.tenant, "payment", src["id"], "payments", str(n))]
            assert (row["status"], row["amount_minor"]) == ("captured", amount)
        assert await conn.fetchval("SELECT count(*) FROM core.invoice") == 60
        assert await conn.fetchval("SELECT count(*) FROM core.order_line") == 120
        assert (
            await conn.fetchval("SELECT count(*) FROM mapping.tps_version") == 4
        )  # one per table, first sync
