"""A BigQuery project reaches core (P5-T1f, ADR-0173), the way ``test_postgres.py`` takes a Postgres there, with the
vendor stood in for (``bigquery_api``). What is a warehouse's own: it is signed in with a service account's key, a
table's rows are read as they lie, which costs its owner nothing, and only what changed is asked for by a query."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from bigquery_api import PROJECT, Google, of
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from owner_database import LINES_HELD, Workers, owner, synced, workers_for

from dcs_common.tenant import TenantContext
from dcs_connector_bigquery import BigQuery
from dcs_connector_sdk.sql.naming import stream_name
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration

SHOP_ORDERS, SHOP_PAYMENTS = stream_name("shop", "orders"), stream_name("shop", "payments")
START = datetime(2026, 1, 5, 4, 30, tzinfo=UTC)
KEYED = {"tableConstraints": {"primaryKey": {"columns": ["id"]}}}
CUSTOMER = [of("name", "STRING"), of("email", "STRING")]
LINE = [of("sku", "STRING"), of("name", "STRING"), of("quantity", "INTEGER"), of("unit_price", "NUMERIC")]
ORDERS = [
    of("id", "INTEGER", "REQUIRED"),
    of("order_number", "STRING"),
    of("ordered_at", "TIMESTAMP"),
    of("status", "STRING"),
    of("total", "NUMERIC"),
    of("currency", "STRING"),
    of("customer", "RECORD", fields=CUSTOMER),
    of("items", "RECORD", "REPEATED", LINE),
    of("updated_at", "TIMESTAMP"),
]
PAYMENTS = [
    of("id", "INTEGER", "REQUIRED"),
    of("amount", "NUMERIC"),
    of("currency", "STRING"),
    of("method", "STRING"),
    of("status", "STRING"),
    of("paid_at", "TIMESTAMP"),
    of("reference", "STRING"),
    of("updated_at", "TIMESTAMP"),
]


def order(n: int) -> dict[str, Any]:
    at = START + timedelta(days=4 * n)
    line = {
        "sku": f"SKU-{n % 9}",
        "name": f"Item {n % 9}",
        "quantity": n % 5 + 1,
        "unit_price": Decimal("100.25"),
    }
    return {
        "id": n,
        "order_number": f"SO-{1000 + n}",
        "ordered_at": at,
        "status": ("delivered", "pending", "cancelled")[n % 3],
        "total": Decimal(f"{n * 250}.50"),
        "currency": "INR",
        "customer": {"name": f"Asha Rao {n}", "email": f"c{n}@example.com"},
        "items": [line, line],
        "updated_at": at,
    }


def payment(n: int) -> dict[str, Any]:
    at = START + timedelta(days=4 * n)
    return {
        "id": n,
        "amount": Decimal(f"{n * 250}.50"),
        "currency": "INR",
        "method": ("upi", "card", "netbanking")[n % 3],
        "status": "failed" if n % 7 == 0 else "captured",
        "paid_at": at,
        "reference": f"pay_{n:08x}",
        "updated_at": at,
    }


@pytest.fixture(scope="module")
def signing() -> tuple[str, str]:
    """A service account's key file, and the public half Google keeps."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem, plain = serialization.Encoding.PEM, serialization.NoEncryption()
    file = {
        "type": "service_account",
        "project_id": PROJECT,
        "private_key": key.private_bytes(pem, serialization.PrivateFormat.PKCS8, plain).decode(),
        "client_email": f"dcs-reader@{PROJECT}.iam.gserviceaccount.com",
    }
    public = key.public_key().public_bytes(pem, serialization.PublicFormat.SubjectPublicKeyInfo)
    return json.dumps(file), public.decode()


@pytest.fixture
def google(signing: tuple[str, str]) -> Iterator[Google]:
    api = Google(signing[1])
    api.put("shop", "orders", ORDERS, [order(n) for n in range(1, 61)], extra=dict(KEYED))
    api.put("shop", "payments", PAYMENTS, [payment(n) for n in range(1, 61)], extra=dict(KEYED))
    yield api
    api.gone()


@pytest.fixture
async def workers(
    control: Any, cluster: Any, s3_client: Any, google: Google, tmp_path: Path
) -> AsyncIterator[Workers]:
    async with workers_for(
        BigQuery, "", control, cluster, s3_client, tmp_path, sessions=lambda policy: google.session()
    ) as found:
        yield found


async def test_a_bigquery_project_reaches_core(
    control: Any, workers: Workers, google: Google, signing: tuple[str, str]
) -> None:
    w, o = workers, await owner(control)
    src = await o.call(
        "POST",
        "/v1/sources",
        201,
        json={
            "channel": "database",
            "connector": "bigquery",
            "name": "Shop",
            "auth_type": "api_key",
            "settings": {"project": PROJECT},
            "credentials": {"service_account_key": signing[0]},
        },
    )
    url = f"/v1/sources/{src['id']}"
    assert (await o.call("POST", f"{url}/check"))["ok"] is True
    looked = (await o.call("POST", f"{url}/discover"))["tables"]
    held = {t["stream"]: t for t in looked["tables"]}
    assert {s: t["key"] for s, t in held.items()} == {SHOP_ORDERS: ["id"], SHOP_PAYMENTS: ["id"]}, held
    chosen = [{"stream": s, "cursor": "updated_at"} for s in (SHOP_ORDERS, SHOP_PAYMENTS)]
    await o.call("PATCH", url, json={"tables": chosen})

    first = await synced(w, o, src["id"])
    assert {s: (t.rows, t.status) for s, t in first.items()} == {
        SHOP_ORDERS: (60, "AUTO_ACCEPTED"),
        f"{SHOP_ORDERS}-items": (120, "AUTO_ACCEPTED"),  # each of the order that its row is (ADR-0193)
        SHOP_PAYMENTS: (60, "AUTO_ACCEPTED"),
    }, first
    # Every row was read as it lies, for nothing. Of each table two questions were asked, neither for its rows: does
    # its key, which Google never enforces, repeat; and how far have its changes come.
    asked = [q["query"] for q in google.queries if not q.get("dryRun")]
    assert ["HAVING count" in q or q.startswith("SELECT max(") for q in asked] == [True] * 4, asked
    google.queries.clear()
    ctx = TenantContext(uuid.UUID(o.id), o.tenant)

    async with w.registry.tenant_db(ctx) as conn:
        for table, entity in ((SHOP_ORDERS, "order"), (SHOP_PAYMENTS, "payment")):
            ids = await conn.fetch(f'SELECT id FROM core."{entity}"')
            made = {core_id(o.tenant, entity, src["id"], table, str(n)) for n in range(1, 61)}
            assert {r["id"] for r in ids} == made, table
        assert (
            await conn.fetchval('SELECT sum(total_minor) FROM core."order"')
            == 250_00 * 60 * 61 // 2 + 50 * 60
        )
        assert tuple(await conn.fetchrow(LINES_HELD)) == (120, 0, 60)

    later = datetime(2026, 10, 1, tzinfo=UTC)
    orders, payments = google.held["shop", "orders"], google.held["shop", "payments"]
    moved = int(later.timestamp()) * 1_000_000
    google.run(orders, "UPDATE {t} SET status = 'delivered', updated_at = ? WHERE id = 1", moved)
    google.add(payments, [{**payment(61), "updated_at": later}])
    second = await synced(w, o, src["id"])
    # what changed, and what stands within the lookback of the cursor
    assert {s: t.rows for s, t in second.items()} == {
        SHOP_ORDERS: 2,
        f"{SHOP_ORDERS}-items": 4,
        SHOP_PAYMENTS: 2,
    }
    assert all(t.notes[0].startswith("carried from") for t in second.values()), second
    asked = [q["query"] for q in google.queries if not q.get("dryRun")]
    changes = [q for q in asked if "ORDER BY" in q]
    assert len(changes) == 2 and all("`updated_at` >" in q for q in changes), asked
    assert google.other_than_reading() == []
    limits = [int(q["maximumBytesBilled"]) for q in google.queries if not q.get("dryRun")]
    assert max(limits) <= 10 * 1024**3  # the panel's, for the whole sync
    async with w.registry.tenant_db(ctx) as conn:
        assert await conn.fetchval('SELECT count(*) FROM core."order"') == 60
        assert await conn.fetchval("SELECT count(*) FROM core.payment") == 61
        assert tuple(await conn.fetchrow(LINES_HELD)) == (120, 0, 60)
        changed = 'SELECT status FROM core."order" WHERE id = $1'
        one = core_id(o.tenant, "order", src["id"], SHOP_ORDERS, "1")
        assert await conn.fetchval(changed, one) == "delivered"
