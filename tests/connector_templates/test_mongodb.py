"""A MongoDB database reaches core (P5-T1e, ADR-0172), on a real server, the way ``test_postgres.py`` takes a Postgres
there. What is MongoDB's own: a document holds its lines. They become a table of their own, as an API's do, and a
document's ``_id`` is its record's identity, which each of its lines names (``_parent_key``, ADR-0193).
"""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bson import Decimal128, ObjectId
from owner_database import LINES_HELD, Workers, owner, synced, workers_for
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from dcs_common.tenant import TenantContext
from dcs_connector_mongodb import MongoDB
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration

IMAGE = "mongo:8.0"
START = datetime(2026, 1, 5, 4, 30, tzinfo=UTC)


def order(n: int) -> dict[str, Any]:
    """An order as a shop's own software keeps it: its customer and its lines inside it."""
    at = START + timedelta(days=4 * n)
    return {
        "_id": ObjectId(f"{n:024x}"),
        "orderNumber": f"SO-{1000 + n}",
        "orderedAt": at,
        "status": ("delivered", "pending", "cancelled")[n % 3],
        "total": Decimal128(f"{n * 250}.50"),
        "currency": "INR",
        "customer": {"name": f"Asha Rao {n}", "email": f"c{n}@example.com"},
        "items": [
            {
                "sku": f"SKU-{n % 9}",
                "name": f"Item {n % 9}",
                "quantity": n % 5 + 1,
                "unitPrice": Decimal128("100.25"),
            }
            for _ in range(2)
        ],
        "updatedAt": at,
        "__v": 0,
    }


def payment(n: int) -> dict[str, Any]:
    at = START + timedelta(days=4 * n)
    return {
        "_id": ObjectId(f"{n:024x}"),
        "amount": Decimal128(f"{n * 250}.50"),
        "currency": "INR",
        "method": ("upi", "card", "netbanking")[n % 3],
        "status": "failed" if n % 7 == 0 else "captured",
        "paidAt": at,
        "reference": f"pay_{n:08x}",
        "updatedAt": at,
    }


@dataclass(frozen=True)
class Client:
    host: str
    port: int
    password: str
    db: Any


@pytest.fixture(scope="module")
def client() -> Iterator[Client]:
    from testcontainers.core.container import DockerContainer

    password = secrets.token_urlsafe(18)
    container = (
        DockerContainer(IMAGE, docker_client_kw={"timeout": 300})
        .with_tmpfs_mount("/data/db", "size=1g")
        .with_env("MONGO_INITDB_ROOT_USERNAME", "root")
        .with_env("MONGO_INITDB_ROOT_PASSWORD", password)
        .with_exposed_ports(27017)
        .with_command("--wiredTigerCacheSizeGB 0.5")
    )
    with container:
        host, port = container.get_container_host_ip(), int(container.get_exposed_port(27017))
        root: MongoClient[dict[str, Any]] = MongoClient(
            host,
            port,
            username="root",
            password=password,
            directConnection=True,
            serverSelectionTimeoutMS=2_000,
        )
        with root:
            until = time.monotonic() + 120
            while True:  # the image starts a server to make the first user, and then the one that listens
                try:
                    root.admin.command("ping")
                    break
                except PyMongoError:
                    if time.monotonic() > until:
                        raise
                    time.sleep(0.5)
            root.shop.orders.insert_many(order(n) for n in range(1, 61))
            root.shop.payments.insert_many(payment(n) for n in range(1, 61))
            root.admin.command(
                "createUser", "dcs_reader", pwd=password, roles=[{"role": "read", "db": "shop"}]
            )
            yield Client(host, port, password, root.shop)


@pytest.fixture
async def workers(
    control: Any, cluster: Any, s3_client: Any, client: Client, tmp_path: Path
) -> AsyncIterator[Workers]:
    async with workers_for(MongoDB, client.host, control, cluster, s3_client, tmp_path) as found:
        yield found


async def test_a_mongodb_database_reaches_core(control: Any, workers: Workers, client: Client) -> None:
    w, o = workers, await owner(control)
    src = await o.call(
        "POST",
        "/v1/sources",
        201,
        json={
            "channel": "database",
            "connector": "mongodb",
            "name": "Shop",
            "auth_type": "basic",
            "settings": {"host": client.host, "port": client.port, "database": "shop"},
            "credentials": {"user": "dcs_reader", "password": client.password},
        },
    )
    url = f"/v1/sources/{src['id']}"
    assert (await o.call("POST", f"{url}/check"))["ok"] is True
    looked = (await o.call("POST", f"{url}/discover"))["tables"]
    held = {t["stream"]: t for t in looked["tables"]}
    assert {s: t["key"] for s, t in held.items()} == {"orders": ["_id"], "payments": ["_id"]}, held
    chosen = [{"stream": s, "cursor": "updatedAt"} for s in ("orders", "payments")]
    await o.call("PATCH", url, json={"tables": chosen})

    first = await synced(w, o, src["id"])
    assert {s: (t.rows, t.status) for s, t in first.items()} == {
        "orders": (60, "AUTO_ACCEPTED"),
        "orders-items": (120, "AUTO_ACCEPTED"),  # each of the order that its document is (ADR-0193)
        "payments": (60, "AUTO_ACCEPTED"),
    }, first
    ctx = TenantContext(uuid.UUID(o.id), o.tenant)

    def held_as(entity: str, stream: str, n: int) -> uuid.UUID:
        return core_id(o.tenant, entity, src["id"], stream, f"{n:024x}")  # the document's own _id

    async with w.registry.tenant_db(ctx) as conn:
        for table, entity in (("orders", "order"), ("payments", "payment")):
            ids = await conn.fetch(f'SELECT id FROM core."{entity}"')
            assert {r["id"] for r in ids} == {held_as(entity, table, n) for n in range(1, 61)}, table
        assert (
            await conn.fetchval('SELECT sum(total_minor) FROM core."order"')
            == 250_00 * 60 * 61 // 2 + 50 * 60
        )
        assert tuple(await conn.fetchrow(LINES_HELD)) == (120, 0, 60)
        keyed_by, order_of, target = await conn.fetchrow(
            "SELECT spec ->> 'source_pk', spec -> 'fields' -> 'order_id' ->> 'expr', target_entity "
            "FROM mapping.mapping_spec WHERE dataset_id = $1",
            uuid.UUID(first["orders-items"].dataset_id),
        )
    assert keyed_by == 'trim(col("_key"))'  # two lines alike are two lines, and the same two in the next sync
    assert (target, order_of) == ("order_line", 'ref_of(order, "orders", trim(col("_parent_key")))')

    later = datetime(2026, 10, 1, tzinfo=UTC)
    client.db.orders.update_one(
        {"_id": ObjectId(f"{1:024x}")}, {"$set": {"status": "delivered", "updatedAt": later}}
    )
    client.db.payments.insert_one({**payment(61), "updatedAt": later})
    second = await synced(w, o, src["id"])
    # what changed, and what stands within the lookback of the cursor
    assert {s: t.rows for s, t in second.items()} == {"orders": 2, "orders-items": 4, "payments": 2}
    assert all(t.notes[0].startswith("carried from") for t in second.values()), second
    async with w.registry.tenant_db(ctx) as conn:
        assert await conn.fetchval('SELECT count(*) FROM core."order"') == 60
        assert await conn.fetchval("SELECT count(*) FROM core.payment") == 61
        assert tuple(await conn.fetchrow(LINES_HELD)) == (120, 0, 60)
        changed = 'SELECT status FROM core."order" WHERE id = $1'
        assert await conn.fetchval(changed, held_as("order", "orders", 1)) == "delivered"
