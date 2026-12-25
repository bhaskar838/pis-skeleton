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
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from dcs_connector_sdk.sql import dictionary
from dcs_connector_sdk.sql.dictionary import Asked, Field, Indexed, Link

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
    "SELECT TABLE_NAME AS name, INDEX_NAME AS index_name, 1 - NON_UNIQUE AS unique_, COLUMN_NAME AS field, "
    "SEQ_IN_INDEX AS place FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE()"
)
FOREIGN_KEYS: Final = (
    "SELECT TABLE_NAME AS name, CONSTRAINT_NAME AS link_name, COLUMN_NAME AS field, "
    "CASE WHEN REFERENCED_TABLE_SCHEMA = DATABASE() THEN NULL ELSE REFERENCED_TABLE_SCHEMA END AS other_schema, "
    "REFERENCED_TABLE_NAME AS other_table, REFERENCED_COLUMN_NAME AS other_field, ORDINAL_POSITION AS place "
    "FROM information_schema.KEY_COLUMN_USAGE "
    "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL"
)
PRIMARY: Final = "PRIMARY"  # what every primary key is called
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


class Declared(dictionary.Declared):
    """``int unsigned``, ``enum('new','paid')``. Its values are read and bound as the driver has them."""

    cache_ok = True
    READ_AS = READ_AS


class Catalog(Asked):
    """The catalog of the connection's own database (one database is one source: there is no schema to name)."""

    ONE = " AND TABLE_NAME = :name"

    def tables(self) -> dict[str, tuple[bool, int | None]]:
        return {
            str(r.name): (r.kind in VIEWS, None if r.estimated is None else int(r.estimated))
            for r in self.rows(TABLES)
            if r.kind not in NOT_TABLES
        }

    def fields(self) -> dict[str, list[Field]]:
        found: dict[str, list[Field]] = defaultdict(list)
        tables = self.tables()
        for r in self.rows(COLUMNS):
            kind = str(r.kind).lower()
            if r.name in tables and kind not in UNREAD:
                moved = MOVED in str(r.extra or "").lower()
                nullable = str(r.nullable).upper() == "YES"
                found[str(r.name)].append(
                    Field(str(r.field), Declared(str(r.declared), kind), nullable, moved)
                )
        return dict(found)

    def primary(self) -> dict[str, list[str | None]]:
        return {
            table: indexes[PRIMARY].columns
            for table, indexes in self.indexed(self.rows(INDEXES)).items()
            if PRIMARY in indexes
        }

    def indexes(self) -> dict[str, dict[str, Indexed]]:
        return {
            table: {name: index for name, index in indexes.items() if name != PRIMARY}
            for table, indexes in self.indexed(self.rows(INDEXES)).items()
        }

    def links(self) -> dict[str, dict[str, Link]]:
        return self.linked(self.rows(FOREIGN_KEYS))


__all__ = ["BY_NUMBER", "MOVED", "READ_AS", "Catalog", "Declared"]
