"""A corner shop's own Postgres database, on a real server: what its software keeps, and what DCS makes of it with no
one's help. Shared by the tests that take it to core: DCS signing in to it (``test_postgres``), and a paired computer
reading it in the shop (``tests/bridge/test_database_core``).
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

import psycopg

AT = "timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days'"
# What a shop's own software keeps: surrogate keys, foreign keys, bookkeeping times, money as numeric. Its statuses are
# the CBM's words: a table with one of its own (``completed``) fails its dry run and waits for a person (ADR-0155).
SHOP = f"""
CREATE TABLE customers (id bigserial PRIMARY KEY, full_name text NOT NULL, email text, phone text, city text,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL);
CREATE TABLE orders (id bigserial PRIMARY KEY, customer_id bigint NOT NULL REFERENCES customers, order_number text,
  ordered_at timestamptz NOT NULL, status text NOT NULL, total_amount numeric(12, 2), currency char(3),
  updated_at timestamptz NOT NULL);
CREATE TABLE order_items (order_id bigint REFERENCES orders, line_no smallint, sku text, product_name text,
  quantity integer, unit_price numeric(12, 2), line_total numeric(12, 2), PRIMARY KEY (order_id, line_no));
CREATE TABLE invoices (id bigserial PRIMARY KEY, invoice_number text NOT NULL, customer_id bigint, issued_on date,
  due_on date, status text, total_amount numeric(12, 2), tax_amount numeric(12, 2), currency char(3),
  updated_at timestamptz NOT NULL);
CREATE TABLE payments (id bigserial PRIMARY KEY, invoice_id bigint REFERENCES invoices, amount numeric(12, 2),
  currency char(3), method text, status text, paid_at timestamptz, reference text, updated_at timestamptz NOT NULL);
INSERT INTO customers (full_name, email, phone, city, created_at, updated_at)
  SELECT (ARRAY['Asha Rao', 'Ravi Kumar', 'Meera Iyer', 'John Dsouza', 'Priya Nair'])[g % 5 + 1] || ' ' || g,
    'c' || g || '@example.com', '98765' || lpad(g::text, 5, '0'), (ARRAY['Pune', 'Mumbai', 'Delhi'])[g % 3 + 1],
    {AT}, {AT} FROM generate_series(1, 40) g;
INSERT INTO orders (customer_id, order_number, ordered_at, status, total_amount, currency, updated_at)
  SELECT g % 40 + 1, 'SO-' || 1000 + g, {AT}, (ARRAY['delivered', 'pending', 'cancelled'])[g % 3 + 1],
    g * 250.5, 'INR', {AT} FROM generate_series(1, 60) g;
INSERT INTO order_items SELECT (g + 1) / 2, g % 2 + 1, 'SKU-' || g % 9, 'Item ' || g % 9, g % 5 + 1, 100 + g,
    (100 + g) * (g % 5 + 1) FROM generate_series(1, 120) g;
INSERT INTO invoices (invoice_number, customer_id, issued_on, due_on, status, total_amount, tax_amount, currency,
    updated_at)
  SELECT 'INV-' || lpad(g::text, 5, '0'), g % 40 + 1, date '2026-01-05' + g * 4, date '2026-01-20' + g * 4,
    (ARRAY['paid', 'issued'])[g % 2 + 1], g * 250.5, g * 25.05, 'INR', {AT} FROM generate_series(1, 60) g;
INSERT INTO payments (invoice_id, amount, currency, method, status, paid_at, reference, updated_at)
  SELECT g, g * 250.5, 'INR', (ARRAY['upi', 'card', 'netbanking'])[g % 3 + 1],
    CASE WHEN g % 7 = 0 THEN 'failed' ELSE 'captured' END, {AT}, 'pay_' || lpad(to_hex(g), 8, '0'), {AT}
  FROM generate_series(1, 60) g;
"""
TABLES = ("customers", "invoices", "order_items", "orders", "payments")
LOADS = {"invoices": "invoice", "orders": "order", "payments": "payment"}  # with no one's help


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
def corner_shop(pg_container: Any) -> Iterator[Client]:
    """The shop's database on a Postgres server, for as long as the block lasts."""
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
        found.run(SHOP)
        found.run(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {name}")
        yield found
    finally:
        server.run(f"DROP DATABASE {name} WITH (FORCE)")
        server.run(f"DROP ROLE {name}")
