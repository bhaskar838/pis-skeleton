"""A small database connector over SQLite and a seeded shop (ADR-0152, ADR-0153), for tests: the SDK's own, the
database contract suite's, and the acquire worker's database path.

``Lite`` reads the file ``settings["path"]`` names, makes each transaction read-only with ``PRAGMA query_only`` and
ignores where the ``Target`` points. ``build`` seeds a shop: ``orders`` (a key, an indexed ``updated_at``),
``order_lines`` (a unique pair and a foreign key), ``customers`` (a unique index, no primary key), ``audit_log`` (no
key), ``Counters`` (a name that needs a hash) and the view ``big_orders``."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Column,
    Connection,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    insert,
    text,
)

from dcs_connector_sdk.sql.connector import DatabaseConnector, Target
from dcs_connector_sdk.types import ResolvedConfig

SPEC: dict[str, Any] = {
    "connector_spec_version": "2.0",
    "connector": "lite",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "key", "title": "Key", "secret": True}]}],
    "config_schema": {
        "type": "object",
        "properties": {"path": {"type": "string", "title": "File", "maxLength": 400}},
        "required": ["path"],
        "additionalProperties": False,
    },
    "streams": [],
    "rate_limit": {"strategy": "fixed", "default_rps": 10},
    "database": {
        "engine": "sqlite",
        "namespace": "database",
        "transport": "file",
        "networks": ["bridge"],
        "snippet": {"language": "shell", "text": "sqlite3 shop.db .tables"},
    },
}
T0 = datetime(2026, 3, 2, 9, 0)  # noqa: DTZ001 - the rows' first change, naive as SQLite keeps it
SYNC = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = SYNC) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@contextmanager
def nearby(cfg: ResolvedConfig) -> Iterator[Target]:
    yield Target("file", "file", 0)


class Lite(DatabaseConnector):
    id = "lite"
    version = "1.0.0"
    DIALECT = "sqlite"
    SPEC_DOC = SPEC

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        return sqlite3.connect(cfg.settings["path"])

    def begin(self, conn: Connection) -> None:
        conn.exec_driver_sql("PRAGMA query_only = ON")


META = MetaData()
ORDERS = Table(
    "orders",
    META,
    Column("id", Integer, primary_key=True),
    Column("amount", Integer),
    Column("note", String),
    Column("updated_at", DateTime, nullable=False, index=True),
)
LINES = Table(
    "order_lines",
    META,
    Column("order_id", Integer, ForeignKey("orders.id"), nullable=False),
    Column("line", Integer, nullable=False),
    Column("modified", DateTime),
    UniqueConstraint("order_id", "line"),
)
CUSTOMERS = Table(
    "customers",
    META,
    Column("code", String, nullable=False),
    Column("name", String),
    Index("customers_code", "code", unique=True),
)
AUDIT = Table("audit_log", META, Column("at", DateTime), Column("what", String))
COUNTERS = Table("Counters", META, Column("id", Integer, primary_key=True), Column("version", Integer))


def build(path: Path, orders: int = 7) -> None:
    engine = create_engine(f"sqlite:///{path}")
    META.create_all(engine)
    with engine.begin() as conn:
        if orders:
            conn.execute(
                insert(ORDERS),
                [
                    {"id": i, "amount": i * 100, "note": f"n{i}", "updated_at": T0 + timedelta(hours=i)}
                    for i in range(1, orders + 1)
                ],
            )
        conn.execute(insert(LINES), [{"order_id": 1, "line": n, "modified": None} for n in (1, 2)])
        conn.execute(insert(CUSTOMERS), [{"code": "C1", "name": "Asha"}])
        conn.execute(insert(AUDIT), [{"at": T0, "what": f"w{i}"} for i in range(5)])
        conn.execute(insert(COUNTERS), [{"id": i, "version": i * 10} for i in range(1, 4)])
        conn.execute(text("CREATE VIEW big_orders AS SELECT id, amount FROM orders WHERE amount > 300"))
    engine.dispose()


def change(path: Path, statement: Any) -> None:
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(statement)
    engine.dispose()


__all__ = [
    "AUDIT",
    "COUNTERS",
    "CUSTOMERS",
    "LINES",
    "ORDERS",
    "SPEC",
    "SYNC",
    "T0",
    "Clock",
    "Lite",
    "build",
    "change",
    "nearby",
]
