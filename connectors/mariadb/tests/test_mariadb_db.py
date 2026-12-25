"""The MariaDB connector against a real MariaDB (P5-T1c, ADR-0171; Docker): the database contract suite, the cases both
engines share (``connectors/mysql/tests/mysql_servers.py``), and what only MariaDB has: tables that keep their history,
sequences, ``UUID`` and ``INET6``, a certificate it makes for itself at every start."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from mysql_servers import MARIADB_IMAGE, NOW, Cases, Shop, open_shop, read, server

from dcs_connector_mariadb import MariaDB
from dcs_connector_mysql import MySQL
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.types import ResolvedConfig

pytestmark = pytest.mark.integration
MORE = [
    "CREATE TABLE prices (id int PRIMARY KEY, price decimal(9, 2)) WITH SYSTEM VERSIONING",
    "INSERT INTO prices VALUES (1, 10), (2, 20)",
    "UPDATE prices SET price = 11 WHERE id = 1",
    "DELETE FROM prices WHERE id = 2",
    "CREATE SEQUENCE order_ids",
    "CREATE TABLE people (id uuid PRIMARY KEY, seen_from inet6, hidden int INVISIBLE)",
    "CREATE TABLE faces (id int PRIMARY KEY, face vector(3) NOT NULL)",
    "INSERT INTO faces VALUES (1, VEC_FromText('[1,2,3]'))",
    """INSERT INTO people (id, seen_from) VALUES
         ('a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', '::1'), ('0b9c4ef8-0000-1000-8000-00805f9b34fb', '::ffff:10.0.0.1'),
         ('ffffffff-ffff-4fff-bfff-ffffffffffff', NULL), ('00000000-0000-1000-8000-000000000001', 'fe80::1')""",
]


@pytest.fixture(scope="module")
def shop() -> Iterator[Shop]:
    with server(MARIADB_IMAGE) as running:
        yield open_shop(running, MariaDB(running.reach).spec()["database"]["snippet"]["text"], MORE)


def test_mariadb_keeps_the_database_contract(shop: Shop) -> None:
    def touch(n: int) -> None:
        shop.server.run([f"UPDATE orders SET updated_at = '2037-01-01' ORDER BY id LIMIT {n}"], "shop")

    def alter() -> None:
        shop.server.run(
            [
                "SET SESSION lock_wait_timeout = 5",
                "ALTER TABLE orders ADD COLUMN extra int",
                "ALTER TABLE orders DROP COLUMN extra",
            ],
            "shop",
        )

    fixture = contract_test.Fixture(
        cfg=shop.reader,
        reach=shop.server.reach,
        stream="orders",
        cursor="updated_at",
        touch=touch,
        owner=shop.owner,
        alter=alter,
    )
    assert contract_test.run(MariaDB, fixture, now=NOW) == []


class TestMariaDB(Cases):
    CONNECTOR = MariaDB
    JSON = '{"amount": 1999.90, "n": [1, 2.5]}'  # MariaDB keeps the text it was given


def test_what_only_mariadb_has(shop: Shop) -> None:
    connector = MariaDB(shop.server.reach, clock=lambda: NOW)
    found = {t.table: t for t in connector.discover(shop.reader)}
    assert "order_ids" not in found
    assert found["prices"].primary_key == ("id",)
    assert read(connector, shop.reader, "prices") == [{"id": 1, "price": "11.00"}]  # today's rows
    assert read(connector, shop.reader, "faces") == [{"id": 1}]  # a model's numbers stay where they are
    small = MariaDB(shop.server.reach, clock=lambda: NOW, limits=Limits(page_rows=1))
    people = read(small, shop.reader, "people")
    assert len({r["id"] for r in people}) == len(people) == 4
    assert {r["id"]: r["seen_from"] for r in people}["a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"] == "::1"


def test_an_owner_who_takes_one_for_the_other_still_connects(shop: Shop) -> None:
    assert MySQL(shop.server.reach).check(shop.reader).ok
    assert len(read(MySQL(shop.server.reach), shop.reader, "orders")) == 25


def test_a_certificate_it_made_for_itself_is_not_trusted_by_itself(shop: Shop) -> None:
    @contextmanager
    def direct(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target("db.shop.example", shop.server.host, shop.server.port)

    assert MariaDB(direct).check(shop.reader).reason == "tls_failed"

    pinned = MariaDB(direct).server_certificate(shop.reader)
    assert reaches(shop, pinned).check(shop.reader).ok


def reaches(shop: Shop, der: bytes) -> MariaDB:
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    from acquire_worker.egress import database_reach
    from acquire_worker.sources import SourceTls

    pem = x509.load_der_x509_certificate(der).public_bytes(Encoding.PEM).decode("ascii")

    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        def lookup(host: str, port: int) -> list[Any]:
            return [(0, 0, 0, "", ("93.184.216.34", port))]

        with database_reach({"hosts": ["host"]}, (), lookup, SourceTls("pinned", pem, check_name=False))(
            ResolvedConfig({**cfg.settings, "host": "db.shop.example"}, "basic", {})
        ) as target:
            tls: Tls = target.tls
            yield Target(target.host, shop.server.host, target.port, tls)

    return MariaDB(there)
