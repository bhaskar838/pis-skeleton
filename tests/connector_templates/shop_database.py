"""A corner shop's own Postgres database, on a real server: what its software keeps, and what DCS makes of it with no
one's help. Shared by the tests that take it to core: DCS signing in to it (``test_postgres``), and a paired computer
reading it in the shop (``tests/bridge/test_database_core``).
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import psycopg

SHOP = (Path(__file__).parent / "shop.sql").read_text(encoding="utf-8")
TABLES = ("customers", "invoices", "order_items", "orders", "payments")
LOADS = {"invoices": "invoice", "orders": "order", "payments": "payment"}  # with no one's help
LINES = "order_items"  # loads too (ADR-0193): the owner's foreign key says which order each line is of
LINKED = (  # what each record refers to: lines without their order, orders without their customer, payments without
    # their invoice, and how many orders a line names
    "SELECT count(*) FILTER (WHERE o.id IS NULL) AS loose_lines, count(DISTINCT l.order_id) AS orders, "
    '(SELECT count(*) FROM core."order" WHERE party_id IS NULL) AS nameless, '
    "(SELECT count(*) FROM core.payment p LEFT JOIN core.invoice i ON i.id = p.invoice_id WHERE i.id IS NULL "
    'OR i.total_minor <> p.amount_minor) AS unpaired FROM core.order_line l LEFT JOIN core."order" o '
    "ON o.id = l.order_id"
)


@dataclass(frozen=True)
class Client:
    """The owner's database, and the read-only user they made for DCS."""

    host: str
    port: int
    database: str
    user: str
    password: str
    admin_password: str

    def run(self, statement: str) -> None:
        with psycopg.connect(
            host=self.host,
            port=self.port,
            user="postgres",
            password=self.admin_password,
            dbname=self.database,
            autocommit=True,
        ) as conn:
            conn.execute(statement)  # type: ignore[call-overload]


@contextmanager
def corner_shop(pg_container: Any, holds: str = SHOP) -> Iterator[Client]:
    """The shop's database on a Postgres server, for as long as the block lasts; or another's, that ``holds`` makes."""
    name = f"dcs_shop_{secrets.token_hex(4)}"
    found = Client(
        pg_container.get_container_host_ip(),
        int(pg_container.get_exposed_port(5432)),
        name,
        name,
        secrets.token_urlsafe(18),
        pg_container.password,
    )
    server = replace(found, database="postgres")
    server.run(f"CREATE DATABASE {name}")
    server.run(f"CREATE ROLE {name} LOGIN PASSWORD '{found.password}'")
    try:
        found.run(holds)
        found.run(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {name}")
        yield found
    finally:
        server.run(f"DROP DATABASE {name} WITH (FORCE)")
        server.run(f"DROP ROLE {name}")
