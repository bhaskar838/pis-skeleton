"""A Snowflake account reaches core (P5-T1f, ADR-0174), the way ``test_bigquery.py`` takes a BigQuery project there,
with the vendor stood in for (``snowflake_api``). What is its own: no secret is typed at all. DCS makes the key pair,
the owner gives the public half to the user the snippet makes, and nothing works until they have."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from owner_database import Workers, owner, synced, workers_for
from snowflake_api import DATABASE, USER, Col, number
from snowflake_api import Warehouse as Account

from dcs_common.tenant import TenantContext
from dcs_connector_snowflake import Snowflake
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration

ORDERS_STREAM, PAYMENTS_STREAM = (
    "orders_24d89888",
    "payments_df581927",
)  # PUBLIC's own; Snowflake's names are in capitals
START = datetime(2026, 1, 5, 4, 30, tzinfo=UTC)
ORDERS = [
    number("ID", nullable=False),
    Col("ORDER_NUMBER", "TEXT"),
    Col("ORDERED_AT", "TIMESTAMP_TZ"),
    Col("STATUS", "TEXT"),
    number("TOTAL", 2),
    Col("CURRENCY", "TEXT"),
    number("CUSTOMER_ID"),
    Col("UPDATED_AT", "TIMESTAMP_TZ"),
]
PAYMENTS = [
    number("ID", nullable=False),
    number("AMOUNT", 2),
    Col("CURRENCY", "TEXT"),
    Col("METHOD", "TEXT"),
    Col("STATUS", "TEXT"),
    Col("PAID_AT", "TIMESTAMP_TZ"),
    Col("REFERENCE", "TEXT"),
    Col("UPDATED_AT", "TIMESTAMP_TZ"),
]


def order(n: int) -> dict[str, Any]:
    at = START + timedelta(days=4 * n)
    return {
        "ID": n,
        "ORDER_NUMBER": f"SO-{1000 + n}",
        "ORDERED_AT": at,
        "STATUS": ("delivered", "pending", "cancelled")[n % 3],
        "TOTAL": n * 250 + 0.5,
        "CURRENCY": "INR",
        "CUSTOMER_ID": n % 40 + 1,
        "UPDATED_AT": at,
    }


def payment(n: int) -> dict[str, Any]:
    at = START + timedelta(days=4 * n)
    return {
        "ID": n,
        "AMOUNT": n * 250 + 0.5,
        "CURRENCY": "INR",
        "METHOD": ("upi", "card", "netbanking")[n % 3],
        "STATUS": "failed" if n % 7 == 0 else "captured",
        "PAID_AT": at,
        "REFERENCE": f"pay_{n:08x}",
        "UPDATED_AT": at,
    }


@pytest.fixture
def account() -> Iterator[Account]:
    before = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    api = Account(before.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode())
    api.put("PUBLIC", "ORDERS", ORDERS, [order(n) for n in range(1, 61)], key=("ID",))
    api.put("PUBLIC", "PAYMENTS", PAYMENTS, [payment(n) for n in range(1, 61)], key=("ID",))
    yield api
    api.gone()


@pytest.fixture
async def workers(
    control: Any, cluster: Any, s3_client: Any, account: Account, tmp_path: Path
) -> AsyncIterator[Workers]:
    async with workers_for(
        Snowflake, "", control, cluster, s3_client, tmp_path, sessions=lambda policy: account.session()
    ) as found:
        yield found


def runs_the_snippet(account: Account, form: dict[str, Any], source: dict[str, Any]) -> None:
    """The account's owner, with the page's snippet filled in: only what it says of the user's key counts here."""
    text = form["database"]["snippet"]["text"]
    known = {**source["database"]["settings"], "public_key": source["database"]["public_key"]}
    for name, value in known.items():
        text = text.replace(f"{{{{{name}}}}}", str(value))
    assert "{{" not in text, text
    [(user, key)] = re.findall(r"ALTER USER (\w+) SET RSA_PUBLIC_KEY = '([A-Za-z0-9+/=]+)'", text)
    assert user == USER
    account.public_key = f"-----BEGIN PUBLIC KEY-----\n{key}\n-----END PUBLIC KEY-----\n"


async def test_a_snowflake_account_reaches_core(control: Any, workers: Workers, account: Account) -> None:
    w, o = workers, await owner(control)
    form = await o.call("GET", "/v1/connectors/snowflake")
    src = await o.call(
        "POST",
        "/v1/sources",
        201,
        json={
            "channel": "database",
            "connector": "snowflake",
            "name": "Shop",
            "auth_type": "generated_key_pair",
            "settings": {"account": "acme-analytics", "database": DATABASE, "user": USER},
        },
    )
    url = f"/v1/sources/{src['id']}"
    refused = await o.call("POST", f"{url}/check")
    assert (refused["ok"], refused["reason"]) == (
        False,
        "unauthorized",
    )  # its owner has still to run the snippet
    runs_the_snippet(account, form, src)
    assert (await o.call("POST", f"{url}/check"))["ok"] is True

    looked = (await o.call("POST", f"{url}/discover"))["tables"]
    held = {t["stream"]: t for t in looked["tables"]}
    assert {s: t["key"] for s, t in held.items()} == {ORDERS_STREAM: ["ID"], PAYMENTS_STREAM: ["ID"]}, held
    chosen = [{"stream": s, "cursor": "UPDATED_AT"} for s in (ORDERS_STREAM, PAYMENTS_STREAM)]
    await o.call("PATCH", url, json={"tables": chosen})

    first = await synced(w, o, src["id"])
    every = dict.fromkeys((ORDERS_STREAM, PAYMENTS_STREAM), (60, "AUTO_ACCEPTED"))
    assert {s: (t.rows, t.status) for s, t in first.items()} == every, [t.notes for t in first.values()]
    ctx = TenantContext(uuid.UUID(o.id), o.tenant)
    async with w.registry.tenant_db(ctx) as conn:
        for table, entity in ((ORDERS_STREAM, "order"), (PAYMENTS_STREAM, "payment")):
            ids = await conn.fetch(f'SELECT id FROM core."{entity}"')
            made = {core_id(o.tenant, entity, src["id"], table, str(n)) for n in range(1, 61)}
            assert {r["id"] for r in ids} == made, table
        total = await conn.fetchval('SELECT sum(total_minor) FROM core."order"')
        assert total == 250_00 * 60 * 61 // 2 + 50 * 60

    # A new pair takes the old one's place at once: the source reads again when its owner has run the snippet again.
    again = await o.call("POST", f"{url}/key-pair")
    assert (await o.call("POST", f"{url}/check"))["reason"] == "unauthorized"
    runs_the_snippet(account, form, again)
    later = datetime(2026, 10, 1, tzinfo=UTC)
    orders, payments = account.held["PUBLIC", "ORDERS"], account.held["PUBLIC", "PAYMENTS"]
    moved = "2026-10-01T00:00:00.000000000+00:00"
    account.run(orders, "UPDATE {t} SET STATUS = 'delivered', UPDATED_AT = ? WHERE ID = 1", moved)
    account.add(payments, [{**payment(61), "UPDATED_AT": later}])
    account.statements.clear()
    second = await synced(w, o, src["id"])
    # what changed, and what stands within the lookback of the cursor
    assert {s: t.rows for s, t in second.items()} == {ORDERS_STREAM: 2, PAYMENTS_STREAM: 2}
    assert all(t.notes[0].startswith("carried from") for t in second.values()), second
    asked = [body["statement"] for body in account.statements]
    changes = [q for q in asked if '"UPDATED_AT" >' in q and "ORDER BY" in q]
    assert len(changes) == 2 and account.other_than_reading() == [], asked
    async with w.registry.tenant_db(ctx) as conn:
        assert await conn.fetchval('SELECT count(*) FROM core."order"') == 60
        assert await conn.fetchval("SELECT count(*) FROM core.payment") == 61
        one = core_id(o.tenant, "order", src["id"], ORDERS_STREAM, "1")
        assert await conn.fetchval('SELECT status FROM core."order" WHERE id = $1', one) == "delivered"
