"""A tenant database for the reference tools' integration tests: ``core`` tables with the columns a tool reads,
``engine_api_v1`` views over them (current, undeleted rows, as the CBM's views) and a run login that may read the
views only, as the runner's would (ADR-0087)."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import psycopg
import pytest


@dataclass(frozen=True)
class Tenant:
    admin: str  # the database, as its owner: seed core here
    dsn: str  # the run login's DSN: the tool reads through this


@pytest.fixture
def tenant_db(pg_container: Any) -> Iterator[Callable[[dict[str, str]], Tenant]]:
    """``make({"party": "id uuid, type text, ..."})``: a database with those core tables and their views."""
    admin = pg_container.get_connection_url()
    base, host = admin.rsplit("/", 1)[0], admin.split("@", 1)[1].rsplit("/", 1)[0]
    made: list[tuple[str, str]] = []

    def make(tables: dict[str, str]) -> Tenant:
        name = f"t_ref_{secrets.token_hex(4)}"
        role, password = f"{name}_run", secrets.token_urlsafe(12)
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {name}")
            conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' CONNECTION LIMIT 2")
        made.append((name, role))
        with psycopg.connect(f"{base}/{name}", autocommit=True) as conn:
            conn.execute("CREATE SCHEMA core")
            conn.execute("CREATE SCHEMA engine_api_v1")
            conn.execute(f"GRANT USAGE ON SCHEMA engine_api_v1 TO {role}")
            for table, columns in tables.items():
                conn.execute(
                    f"CREATE TABLE core.{table} ({columns},"
                    " is_current boolean NOT NULL DEFAULT true, is_deleted boolean NOT NULL DEFAULT false)"
                )
                conn.execute(
                    f"CREATE VIEW engine_api_v1.{table} AS"
                    f" SELECT * FROM core.{table} WHERE is_current AND NOT is_deleted"
                )
                conn.execute(f"GRANT SELECT ON engine_api_v1.{table} TO {role}")
        return Tenant(f"{base}/{name}", f"postgresql://{role}:{password}@{host}/{name}")

    yield make
    with psycopg.connect(admin, autocommit=True) as conn:
        for name, role in made:
            conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
            conn.execute(f"DROP ROLE {role}")
