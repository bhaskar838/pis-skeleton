"""What a MySQL or MariaDB database holds, read from ``information_schema`` (ADR-0171 §3): four queries for a whole
database, however many tables, by a user who may only ``SELECT``.

SQLAlchemy asks each table for its ``SHOW CREATE TABLE`` and reads the text back. That needs ``SHOW VIEW`` for a view,
stops at the first view whose tables or definer are gone (they stay behind after a restore), takes a unique index over
``(a, (lower(b)))`` for one over ``a``, and passes values through its own types: a ``TIME`` of 27 hours becomes 03:00, a
``SET`` loses its order, a ``DOUBLE`` its last digits. So a column's type here is ``Declared``: the server's own words
for it, and the Python type the driver reads it as.

Left out: a sequence (MariaDB keeps them as tables), and a ``VECTOR`` column: a model's numbers, which the driver
cannot read.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import Column, Connection, Index, MetaData, PrimaryKeyConstraint, Table, text
from sqlalchemy.engine.interfaces import (
    ReflectedColumn,
    ReflectedForeignKeyConstraint,
    ReflectedIndex,
    ReflectedPrimaryKeyConstraint,
    ReflectedUniqueConstraint,
)
from sqlalchemy.engine.reflection import ObjectKind
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.sql.elements import quoted_name
from sqlalchemy.types import UserDefinedType

from dcs_connector_sdk.sql.discovery import Place

TABLES: Final = (
    "SELECT TABLE_NAME AS name, TABLE_TYPE AS kind, TABLE_ROWS AS estimated "
    "FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()"
)
COLUMNS: Final = (
    "SELECT TABLE_NAME AS name, COLUMN_NAME AS field, DATA_TYPE AS kind, COLUMN_TYPE AS declared, "
    "IS_NULLABLE AS nullable, EXTRA AS extra, ORDINAL_POSITION AS place "
    "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()"
)
INDEXES: Final = (
    "SELECT TABLE_NAME AS name, INDEX_NAME AS index_name, NON_UNIQUE AS repeats, COLUMN_NAME AS field, "
    "SEQ_IN_INDEX AS place FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE()"
)
FOREIGN_KEYS: Final = (
    "SELECT TABLE_NAME AS name, CONSTRAINT_NAME AS constraint_name, COLUMN_NAME AS field, "
    "CASE WHEN REFERENCED_TABLE_SCHEMA = DATABASE() THEN NULL ELSE REFERENCED_TABLE_SCHEMA END AS other_schema, "
    "REFERENCED_TABLE_NAME AS other_table, REFERENCED_COLUMN_NAME AS other_field, ORDINAL_POSITION AS place "
    "FROM information_schema.KEY_COLUMN_USAGE "
    "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL"
)
ONE: Final = " AND TABLE_NAME = :name"
VIEWS: Final = frozenset({"VIEW", "SYSTEM VIEW"})
NOT_TABLES: Final = frozenset({"SEQUENCE", "TEMPORARY"})
UNREAD: Final = frozenset({"vector"})
MOVED: Final = "on update current_timestamp"  # EXTRA says it, in the case and company each server likes

# How the driver reads each type (``connector.CONVERSIONS``). One not here is read as its text or its bytes, and is no
# cursor.
READ_AS: Final[Mapping[str, type[Any]]] = {
    **dict.fromkeys(("tinyint", "smallint", "mediumint", "int", "integer", "bigint", "year", "bit"), int),
    **dict.fromkeys(("decimal", "numeric"), Decimal),
    **dict.fromkeys(("float", "double"), float),
    "date": date,
    **dict.fromkeys(("datetime", "timestamp"), datetime),
    **dict.fromkeys(("char", "varchar", "tinytext", "text", "mediumtext", "longtext"), str),
    **dict.fromkeys(("enum", "set", "time", "json", "uuid", "inet4", "inet6"), str),
    **dict.fromkeys(("binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"), bytes),
}
BY_NUMBER: Final = frozenset(
    {"enum", "set"}
)  # ordered by their place in the declaration, compared as their text


class Declared(UserDefinedType[Any]):
    """A column's type in the server's words (``int unsigned``, ``enum('new','paid')``). Its values are read and bound
    as the driver has them: nothing of SQLAlchemy's stands between."""

    cache_ok = True

    def __init__(self, declared: str, kind: str) -> None:
        self.declared, self.kind = declared, kind

    def get_col_spec(self, **_: Any) -> str:
        return self.declared

    @property
    def python_type(self) -> type[Any]:
        found = READ_AS.get(self.kind)
        if found is None:
            raise NotImplementedError
        return found


@dataclass(frozen=True)
class _Field:
    name: str
    type: Declared
    nullable: bool
    moved: bool  # by the server, on every change of its row


class Catalog:
    """The catalog of the connection's own database, as discovery reads it (``discovery.Catalogue``). Asked once: a
    connector's session is short, and its database does not change shape while a table is read."""

    def __init__(self, conn: Connection, name: str | None = None) -> None:
        self.conn, self.name = conn, name
        self._kept: dict[str, list[Any]] = {}

    def _rows(self, query: str) -> list[Any]:
        """``query``'s rows, a table's in its own order. Some servers find ``Orders`` for ``orders``: names are
        compared again here."""
        if query not in self._kept:
            if self.name is None:
                rows = list(self.conn.execute(text(query)))
            else:
                rows = [
                    r
                    for r in self.conn.execute(text(query + ONE), {"name": self.name})
                    if r.name == self.name
                ]
            self._kept[query] = rows if query is TABLES else sorted(rows, key=lambda r: int(r.place))
        return self._kept[query]

    # -- what the rows say -----------------------------------------------------------------------------------------

    def tables(self) -> dict[str, tuple[bool, int | None]]:
        """Each table or view: whether it is a view, and how many rows the server thinks it has."""
        return {
            str(r.name): (r.kind in VIEWS, None if r.estimated is None else int(r.estimated))
            for r in self._rows(TABLES)
            if r.kind not in NOT_TABLES
        }

    def fields(self) -> dict[str, list[_Field]]:
        found: dict[str, list[_Field]] = defaultdict(list)
        tables = self.tables()
        for r in self._rows(COLUMNS):
            kind = str(r.kind).lower()
            if r.name in tables and kind not in UNREAD:
                moved = MOVED in str(r.extra or "").lower()
                nullable = str(r.nullable).upper() == "YES"
                found[str(r.name)].append(
                    _Field(str(r.field), Declared(str(r.declared), kind), nullable, moved)
                )
        return dict(found)

    def indexes(self) -> dict[str, dict[str, tuple[bool, list[str | None]]]]:
        """Table → index → whether it is unique, and its columns in order. None is an expression, or a column DCS does
        not read: an index with one identifies no row DCS could tell from another."""
        found: dict[str, dict[str, tuple[bool, list[str | None]]]] = defaultdict(dict)
        read = {(table, f.name) for table, fields in self.fields().items() for f in fields}
        for r in self._rows(INDEXES):
            _, columns = found[str(r.name)].setdefault(str(r.index_name), (not int(r.repeats), []))
            columns.append(str(r.field) if (r.name, r.field) in read else None)
        return dict(found)

    # -- as discovery asks (one database is one source: there is no schema to name) ----------------------------------

    def get_table_names(self, schema: str | None = None) -> list[str]:
        return sorted(name for name, (view, _) in self.tables().items() if not view)

    def get_view_names(self, schema: str | None = None) -> list[str]:
        return sorted(name for name, (view, _) in self.tables().items() if view)

    def get_multi_columns(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.ANY
    ) -> dict[Place, list[ReflectedColumn]]:
        return {
            (None, table): [
                {"name": f.name, "type": f.type, "nullable": f.nullable, "default": None} for f in fields
            ]
            for table, fields in self.fields().items()
        }

    def get_multi_pk_constraint(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.ANY
    ) -> dict[Place, ReflectedPrimaryKeyConstraint]:
        return {
            (None, table): {"name": None, "constrained_columns": [c for c in columns if c is not None]}
            for table, indexes in self.indexes().items()
            for name, (_, columns) in indexes.items()
            if name == "PRIMARY" and None not in columns
        }

    def get_multi_unique_constraints(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedUniqueConstraint]]:
        return {}  # each is a unique index

    def get_multi_indexes(self, schema: str | None = None) -> dict[Place, list[ReflectedIndex]]:
        return {
            (None, table): [
                {"name": name, "unique": unique, "column_names": columns}
                for name, (unique, columns) in indexes.items()
            ]
            for table, indexes in self.indexes().items()
        }

    def get_multi_foreign_keys(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedForeignKeyConstraint]]:
        found: dict[Place, dict[str, ReflectedForeignKeyConstraint]] = defaultdict(dict)
        for r in self._rows(FOREIGN_KEYS):
            named = found[(None, str(r.name))].setdefault(
                str(r.constraint_name),
                {
                    "name": str(r.constraint_name),
                    "constrained_columns": [],
                    "referred_schema": None if r.other_schema is None else str(r.other_schema),
                    "referred_table": str(r.other_table),
                    "referred_columns": [],
                },
            )
            named["constrained_columns"].append(str(r.field))
            named["referred_columns"].append(str(r.other_field))
        return {place: list(keys.values()) for place, keys in found.items()}

    # -- as reading asks -------------------------------------------------------------------------------------------

    def table(self, name: str) -> Table:
        """``name`` to ``SELECT`` from, with the key the server keeps. Every name is quoted: a word one release reserves
        was a column of the one before."""
        fields = self.fields().get(name)
        if not fields:
            raise NoSuchTableError(name)
        columns = [Column(quoted_name(f.name, quote=True), f.type, nullable=f.nullable) for f in fields]
        table = Table(quoted_name(name, quote=True), MetaData(), *columns)
        for index_name, (unique, parts) in self.indexes().get(name, {}).items():
            named = [p for p in parts if p is not None]
            if len(named) != len(parts):
                continue
            if index_name == "PRIMARY":
                table.append_constraint(PrimaryKeyConstraint(*named))
            elif unique:
                Index(index_name, *(table.columns[p] for p in named), unique=True)
        return table


__all__ = ["BY_NUMBER", "MOVED", "READ_AS", "Catalog", "Declared"]
