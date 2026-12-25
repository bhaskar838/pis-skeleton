"""The Access file a shop's billing software keeps, from the computer it lies on to core (P5-T5c, ADR-0180). The agent
and the relay are the real programs, and every worker does its own work (``bridge_business``). One part stands in:
Access' ODBC driver is Windows' alone, so this agent is built with one that reads SQLite (``ODBC_STAND_IN``) and is as
sparing with what it says as Access' is: no primary keys, no foreign keys, and every column may be empty. What the real
drivers say of real files is tested on Windows (``internal/database``, ADR-0179).

What it shows: tables named as people name them in Access, spaces and all, are found and chosen in DCS as any
database's; invoices, orders and payments load with no one's help, each keyed by its unique index; the next sync brings
what changed since and updates the same records. DCS never learns where the file is or its password.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bridge_business import Business, Workers, working
from bridge_programs import ODBC_STAND_IN, Machine, Office, built, relay, until

from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.sql.odbc import Odbc
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration

PASSWORD = "Tally-Ho-99"
TABLES = {
    "Customers": "ID INTEGER, `Customer Name` VARCHAR(80), Phone VARCHAR(20), City VARCHAR(40)",
    "Orders": "ID INTEGER, `Order Number` VARCHAR(20), `Customer ID` INTEGER, `Order Date` MOMENT, Status VARCHAR(20), "
    "`Total Amount` NUMERIC(12, 2), `Updated At` MOMENT",
    "Order Details": "`Order ID` INTEGER, `Line No` INTEGER, SKU VARCHAR(20), Quantity INTEGER, "
    "`Unit Price` NUMERIC(12, 2)",
    "Invoices": "ID INTEGER, `Invoice Number` VARCHAR(20), `Customer ID` INTEGER, `Invoice Date` MOMENT, "
    "`Due Date` MOMENT, Status VARCHAR(20), `Total Amount` NUMERIC(12, 2), `Tax Amount` NUMERIC(12, 2), "
    "`Updated At` MOMENT",
    "Payments": "ID INTEGER, `Invoice ID` INTEGER, Amount NUMERIC(12, 2), Method VARCHAR(20), Status VARCHAR(20), "
    "`Paid At` MOMENT, Reference VARCHAR(40), `Updated At` MOMENT",
}
KEYS = {**dict.fromkeys(TABLES, ("ID",)), "Order Details": ("Order ID", "Line No")}
LOADS = {"Invoices": "invoice", "Orders": "order", "Payments": "payment"}  # with no one's help


def at(n: int) -> str:
    """As Access keeps it: with no time zone."""
    return f"{datetime(2026, 1, 5, 10, tzinfo=UTC) + timedelta(days=4 * n):%Y-%m-%d %H:%M:%S}"


def shop(file: Path) -> None:
    rows: dict[str, list[tuple[Any, ...]]] = {
        "Customers": [
            (n, f"Asha Rao {n}", f"98765{n:05}", ("Pune", "Mumbai", "Delhi")[n % 3]) for n in range(1, 41)
        ],
        "Orders": [
            (
                n,
                f"SO-{1000 + n}",
                n % 40 + 1,
                at(n),
                ("delivered", "pending", "cancelled")[n % 3],
                n * 250.5,
                at(n),
            )
            for n in range(1, 61)
        ],
        "Order Details": [
            ((n + 1) // 2, n % 2 + 1, f"SKU-{n % 9}", n % 5 + 1, 100 + n) for n in range(1, 121)
        ],
        "Invoices": [
            (
                n,
                f"INV-{n:05}",
                n % 40 + 1,
                at(n),
                at(n + 4),
                ("paid", "issued")[n % 2],
                n * 250.5,
                n * 25.05,
                at(n),
            )
            for n in range(1, 61)
        ],
        "Payments": [
            (
                n,
                n,
                n * 250.5,
                ("upi", "card", "netbanking")[n % 3],
                "captured" if n % 7 else "failed",
                at(n),
                f"pay_{n:08x}",
                at(n),
            )
            for n in range(1, 61)
        ],
    }
    with sqlite3.connect(file) as db:
        for table, columns in TABLES.items():
            db.execute(f"CREATE TABLE `{table}` ({columns})")
            key = ", ".join(f"`{name}`" for name in KEYS[table])
            db.execute(f"CREATE UNIQUE INDEX `{table} key` ON `{table}` ({key})")
            some = ", ".join("?" for _ in rows[table][0])
            db.executemany(f"INSERT INTO `{table}` VALUES ({some})", rows[table])


@pytest.fixture
async def workers(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Workers]:
    async with working(control, cluster, s3_client, tmp_path, {"odbc": Odbc}) as made:
        yield made


async def test_an_access_file_reaches_core(
    control: Any, cluster: Any, workers: Workers, s3_container: dict[str, str], tmp_path: Path
) -> None:
    office = await Office.opened(control, cluster, "Corner Shop")
    await office.says(industry="retail.d2c", business_model="product_sales", currency="INR")
    b = Business(office, workers)
    file = tmp_path / "Billing Data.mdb"
    shop(file)

    async def call(method: str, path: str, **kw: Any) -> Any:
        r = await control.client.request(method, path, headers=office.headers, **kw)
        assert r.status_code == 200, r.text
        return r.json()

    with relay(cluster, s3_container, tmp_path) as port:
        agent_program = built("bridge_agent", "./cmd/dcs-bridge", tags=ODBC_STAND_IN)
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem", program=agent_program)
        pc.leave_code(await office.pairing_code())
        with pc.on():
            await until("the machine is online", office.machine)
            pc.allows("ADAPTER_ODBC", "Billing", source="file", file=str(file), password=PASSWORD)
            agent = await until("the file is there", lambda: office.machine("ready"))
            source = await b.source(agent, "Shop")
            url = f"/v1/sources/{source}"

            looked = await call("POST", f"{url}/discover")
            assert (looked["looking"], looked["tables"]["reason"]) == (False, None), looked
            held = {t["title"]: t for t in looked["tables"]["tables"]}
            assert {t: tuple(held[t]["key"]) for t in held} == KEYS
            streams = {t: held[t]["stream"] for t in TABLES}
            assert streams == {t: stream_name(None, t) for t in TABLES}
            chosen = [
                {"stream": s, "cursor": "Updated At" if "Updated At" in held[t]["cursors"] else None}
                for t, s in streams.items()
            ]
            assert [c["cursor"] for c in chosen] == [None, "Updated At", None, "Updated At", "Updated At"]
            made = await call("PATCH", url, json={"tables": chosen})
            assert len(made["bridge"]["tables"]) == len(TABLES)

            first = await b.tables(source)
            with sqlite3.connect(file) as db:  # the billing software, on the next day
                db.execute(
                    "UPDATE Payments SET Status = 'captured', `Updated At` = '2026-10-01 09:00:00' WHERE ID = 7"
                )
                db.execute(
                    "INSERT INTO Payments VALUES (61, 1, 99.99, 'upi', 'captured', '2026-10-02 09:00:00', "
                    "'pay_new', '2026-10-02 09:00:00')"
                )
            second = await b.tables(source)

    rows = {t: first[s].rows for t, s in streams.items()}
    assert rows == {"Customers": 40, "Orders": 60, "Order Details": 120, "Invoices": 60, "Payments": 60}
    assert {t for t, s in streams.items() if first[s].status == "AUTO_ACCEPTED"} == set(LOADS), first
    # the changed row, the new one and those within the lookback of the cursor; an order's lines have no cursor
    assert (second[streams["Payments"]].rows, second[streams["Order Details"]].rows) == (3, 120)
    assert all(second[streams[t]].notes[0].startswith("carried from") for t in LOADS), second

    tenant = office.org["tenant_id"]
    async with b.tenant() as conn:
        for table, entity in LOADS.items():
            ids = {r["id"] for r in await conn.fetch(f'SELECT id FROM core."{entity}"')}
            numbers = range(1, 62 if table == "Payments" else 61)
            assert ids == {core_id(tenant, entity, source, streams[table], str(n)) for n in numbers}, table
        assert await conn.fetchval("SELECT sum(total_minor) FROM core.invoice") == 250_50 * 60 * 61 // 2
        changed = await conn.fetchrow(
            "SELECT status, amount_minor FROM core.payment WHERE id = $1",
            core_id(tenant, "payment", source, streams["Payments"], "7"),
        )
    assert (changed["status"], changed["amount_minor"]) == ("captured", 175350)

    known = json.dumps([await call("GET", "/v1/bridge/agents"), await call("GET", url)])
    said = json.dumps(pc.said())
    assert "Billing" in known
    assert "job finished" in said
    for secret in (PASSWORD, file.name, str(tmp_path)):
        assert secret not in known, "DCS was told where the file is, or how to open it"
        assert secret not in said
    assert not any(f"`{table}`" in said or f'"{table}"' in said for table in TABLES)
