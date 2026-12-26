"""A database under somebody's desk, from the computer beside it to core (P5-T5b, ADR-0178), on a real server. The agent
and the relay are the real programs, and every worker does its own work (``bridge_business``).

What it shows: its owner allows it on the computer's page, and chooses its tables in DCS as they do for a database DCS
signs in to; orders with their lines, invoices and payments load with no one's help, keyed by the table's own primary
key and linked by its foreign keys (ADR-0193), and so are the very records DCS's own connector makes of the same shop
(``tests/connector_templates/test_postgres``); the next sync brings what changed, carries the mappings and updates the
same records. DCS never learns where the database is or its password, and the computer's log names no table.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from bridge_business import Business, Workers, working
from bridge_programs import Machine, Office, relay, until
from shop_database import LINES, LINKED, LOADS, TABLES, Client, corner_shop

from dcs_connector_postgres import Postgres
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration


@pytest.fixture
def shop(pg_container: Any) -> Iterator[Client]:
    with corner_shop(pg_container) as found:
        yield found


@pytest.fixture
async def workers(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Workers]:
    async with working(control, cluster, s3_client, tmp_path, {"postgres": Postgres}) as made:
        yield made


async def test_a_database_in_an_office_reaches_core_as_the_same_records(
    control: Any, cluster: Any, workers: Workers, shop: Client, s3_container: dict[str, str], tmp_path: Path
) -> None:
    office = await Office.opened(control, cluster, "Corner Shop")
    await office.says(industry="retail.d2c", business_model="product_sales", currency="INR")
    b = Business(office, workers)

    async def call(method: str, path: str, **kw: Any) -> Any:
        r = await control.client.request(method, path, headers=office.headers, **kw)
        assert r.status_code == 200, r.text
        return r.json()

    with relay(cluster, s3_container, tmp_path) as port:
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem")
        pc.leave_code(await office.pairing_code())
        with pc.on():
            await until("the machine is online", office.machine)
            pc.allows(
                "ADAPTER_SQL",
                "Billing",
                engine=str(int(pb.DATABASE_ENGINE_POSTGRES)),
                computer=shop.host,
                port=str(shop.port),
                database=shop.database,
                user=shop.user,
                password=shop.password,
            )
            agent = await until("the database is there", lambda: office.machine("ready"))
            source = await b.source(agent, "Shop")
            url = f"/v1/sources/{source}"

            looked = await call("POST", f"{url}/discover")
            assert (looked["looking"], looked["tables"]["reason"]) == (False, None), looked
            held = {t["stream"]: t for t in looked["tables"]["tables"]}
            assert sorted(held) == sorted(TABLES)
            assert held["order_items"]["key"] == ["order_id", "line_no"]
            cursors = {t: "updated_at" if "updated_at" in held[t]["cursors"] else None for t in TABLES}
            assert cursors == {**dict.fromkeys(TABLES, "updated_at"), "order_items": None}
            chosen = [{"stream": t, "cursor": c} for t, c in cursors.items()]
            made = await call("PATCH", url, json={"tables": chosen})
            assert len(made["bridge"]["tables"]) == len(TABLES)

            first = await b.tables(source)
            shop.run(
                "UPDATE payments SET status = 'captured', updated_at = timestamptz '2026-10-01 00:00:00+00' "
                "WHERE id = 7;"
                "INSERT INTO payments (id, invoice_id, amount, currency, method, status, paid_at, reference, "
                "updated_at) VALUES (61, 1, 99.99, 'INR', 'upi', 'captured', '2026-10-02', 'pay_new', '2026-10-02')"
            )
            second = await b.tables(source)

    # as many rows, and as many of them loaded, as when DCS signs in to the same shop itself
    assert {t: first[t].rows for t in TABLES} == {
        "customers": 40,
        "invoices": 60,
        "order_items": 120,
        "orders": 60,
        "payments": 60,
    }
    assert {t for t in TABLES if first[t].status == "AUTO_ACCEPTED"} == {*LOADS, LINES}, first
    # the changed row, the new one and those within the lookback of the cursor; an order's lines have no cursor
    assert (second["payments"].rows, second["order_items"].rows) == (3, 120)
    assert all(second[t].notes[0].startswith("carried from") for t in (*LOADS, LINES)), second

    tenant = office.org["tenant_id"]
    async with b.tenant() as conn:
        for table, entity in LOADS.items():
            ids = {r["id"] for r in await conn.fetch(f'SELECT id FROM core."{entity}"')}
            rows = range(1, 62 if table == "payments" else 61)
            assert ids == {core_id(tenant, entity, source, table, str(n)) for n in rows}, table
        assert await conn.fetchval("SELECT sum(total_minor) FROM core.invoice") == 250_50 * 60 * 61 // 2
        assert await conn.fetchval("SELECT count(*) FROM core.order_line") == 120
        # the payment that came since is of invoice 1, but not all of it
        assert tuple(await conn.fetchrow(LINKED)) == (0, 60, 0, 1)
        changed = await conn.fetchrow(
            "SELECT status, amount_minor FROM core.payment WHERE id = $1",
            core_id(tenant, "payment", source, "payments", "7"),
        )
    assert (changed["status"], changed["amount_minor"]) == ("captured", 175350)

    known = json.dumps([await call("GET", "/v1/bridge/agents"), await call("GET", url)])
    said = json.dumps(pc.said())
    assert "Billing" in known
    assert "job finished" in said
    for secret in (shop.password, shop.database):  # the database and its user share a name
        assert secret not in known, "DCS was told where it is, or how to sign in"
        assert secret not in said
    assert not any(table in said for table in TABLES)
