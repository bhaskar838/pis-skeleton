"""What a SQL Server database holds, read from its catalog views (``sys.*``), which show a user the tables it has some
right to and nothing else: a few queries for each schema, however many tables.

A column's type is ``Declared``: the server's own words for it, how its values leave the server, and how they go back.
Dates with a time are asked for as text (style 126, ISO 8601): the driver gives them to the microsecond, and the server
keeps them ten times finer. Every value DCS sends back, to go on after it, is cast to the column's own type. A
``varchar`` above all: sent as ``nvarchar``, as the driver sends text, the server would compare it by other rules than
it orders the column by, and pages would leave rows out.

Left out: a column only the owner's own programs can decrypt (Always Encrypted), the ones a graph table keeps for
itself, a ``vector`` (a model's numbers), and a type the owner's own .NET code makes.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import Connection, case, func, literal_column, text
from sqlalchemy.sql.elements import ColumnElement

from dcs_connector_sdk.sql import dictionary
from dcs_connector_sdk.sql.dictionary import Asked, Field, Indexed, Link
from dcs_connector_sdk.sql.values import single

OF_THE_OWNER: Final = "o.type IN ('U', 'V') AND o.is_ms_shipped = 0"
HERE: Final = f"o.schema_id = SCHEMA_ID(:space) AND {OF_THE_OWNER}"
SPACES: Final = (
    "SELECT s.name AS name FROM sys.schemas AS s WHERE s.name NOT IN ('sys', 'INFORMATION_SCHEMA') "
    f"AND EXISTS (SELECT 1 FROM sys.objects AS o WHERE o.schema_id = s.schema_id AND {OF_THE_OWNER}) ORDER BY s.name"
)
TABLES: Final = (
    "SELECT o.name AS name, CASE o.type WHEN 'V' THEN 1 ELSE 0 END AS seen, "
    "(SELECT SUM(p.rows) FROM sys.partitions AS p WHERE p.object_id = o.object_id AND p.index_id IN (0, 1)) "
    f"AS estimated FROM sys.objects AS o WHERE {HERE}"
)
# What newer servers say of a column, and what stands for it where the server does not have it. Its version would not
# tell: Azure's says 12, and has them all.
NEWER: Final[Mapping[str, str]] = {
    "encryption_type": "secret",
    "graph_type": "own",
    "generated_always_type": "made",
}
KNOWN: Final = (
    "SELECT c.name FROM sys.all_columns AS c WHERE c.object_id = OBJECT_ID('sys.columns') AND c.name IN ("
    + ", ".join(f"'{name}'" for name in NEWER)
    + ")"
)
# A type goes by its own name, and one its owner made of another (``phone`` of ``nvarchar(20)``) by the other's, as the
# server's ``sysname`` does. The number beneath would not tell: it is one for several of the server's own. Who may only
# read is not shown the owner's types: there the number tells, and tells nothing of one made of .NET code.
COLUMNS: Final = (
    "SELECT o.name AS name, c.name AS field, CASE WHEN t.name IS NULL OR t.is_user_defined = 1 OR t.name = 'sysname' "
    "THEN TYPE_NAME(c.system_type_id) ELSE t.name END AS kind, "
    "CASE WHEN t.is_assembly_type = 1 AND t.is_user_defined = 1 THEN 1 ELSE 0 END AS foreign_, "
    "c.max_length AS bytes_, c.precision AS digits, c.scale AS scale, c.collation_name AS sorted_by, "
    "c.is_nullable AS nullable, c.column_id AS place, {newer} FROM sys.columns AS c "
    "JOIN sys.objects AS o ON o.object_id = c.object_id LEFT JOIN sys.types AS t ON t.user_type_id = c.user_type_id "
    f"WHERE {HERE}"
)
INDEXES: Final = (
    "SELECT o.name AS name, i.name AS index_name, i.is_primary_key AS first_, "
    "CASE WHEN i.is_unique = 1 AND i.has_filter = 0 AND i.is_disabled = 0 THEN 1 ELSE 0 END AS unique_, "
    "c.name AS field, k.key_ordinal AS place FROM sys.indexes AS i "
    "JOIN sys.objects AS o ON o.object_id = i.object_id "
    "JOIN sys.index_columns AS k ON k.object_id = i.object_id AND k.index_id = i.index_id AND k.key_ordinal > 0 "
    "JOIN sys.columns AS c ON c.object_id = k.object_id AND c.column_id = k.column_id "
    f"WHERE i.type IN (1, 2, 7) AND i.is_hypothetical = 0 AND {HERE}"
)
LINKS: Final = (
    "SELECT o.name AS name, f.name AS link_name, c.name AS field, "
    "CASE OBJECT_SCHEMA_NAME(f.referenced_object_id) WHEN SCHEMA_NAME(o.schema_id) THEN NULL "
    "ELSE OBJECT_SCHEMA_NAME(f.referenced_object_id) END AS other_schema, "
    "OBJECT_NAME(f.referenced_object_id) AS other_table, "
    "COL_NAME(f.referenced_object_id, k.referenced_column_id) AS other_field, k.constraint_column_id AS place "
    "FROM sys.foreign_keys AS f JOIN sys.objects AS o ON o.object_id = f.parent_object_id "
    "JOIN sys.foreign_key_columns AS k ON k.constraint_object_id = f.object_id "
    "JOIN sys.columns AS c ON c.object_id = k.parent_object_id AND c.column_id = k.parent_column_id "
    f"WHERE COL_NAME(f.referenced_object_id, k.referenced_column_id) IS NOT NULL AND {HERE}"
)

# How each type is read. One not here is left out.
READ_AS: Final[Mapping[str, type[Any]]] = {
    **dict.fromkeys(("tinyint", "smallint", "int", "bigint"), int),
    "bit": bool,
    **dict.fromkeys(("decimal", "numeric", "money", "smallmoney"), Decimal),
    **dict.fromkeys(("float", "real"), float),
    "date": date,
    **dict.fromkeys(("datetime", "smalldatetime", "datetime2", "datetimeoffset"), datetime),
    **dict.fromkeys(("char", "varchar", "text", "nchar", "nvarchar", "ntext", "xml", "json"), str),
    **dict.fromkeys(("time", "uniqueidentifier", "sql_variant", "hierarchyid", "geometry", "geography"), str),
    **dict.fromkeys(("binary", "varbinary", "image", "timestamp"), bytes),
}
MOMENTS: Final = tuple(kind for kind, read in READ_AS.items() if read is datetime)
# made of .NET code, and the server's own
OF_MICROSOFT: Final = frozenset({"hierarchyid", "geometry", "geography"})
SORTED: Final = frozenset({"char", "varchar"})  # text in one code page, with an order of its own
COLLATION: Final = re.compile(r"[A-Za-z0-9_]+")
ANY: Final = "sql_variant"
MOVED: Final = "timestamp"  # ``rowversion``'s older name, and the catalog's
KEPT_AS: Final = "binary(8)"  # what one is anywhere but in its own column
ROW_START: Final = 1  # a temporal table's: when the transaction that wrote the row began
SEVENTHS: Final = re.compile(r"\.(\d{1,7})")
# the digits of a second they take
OLDER: Final = {"datetime": ("milliseconds", 3), "smalldatetime": ("seconds", 0)}
LONGEST: Final[ColumnElement[Any]] = literal_column("nvarchar(max)")
ISO: Final[ColumnElement[Any]] = literal_column("126")


def iso(value: str) -> str:
    """The server's date-time as Python writes one: no fraction where there is none, six digits, and the seventh only
    where it says something."""

    def shorter(found: re.Match[str]) -> str:
        digits = found[1].ljust(7, "0")
        if digits[6] != "0":
            return f".{digits}"
        return "" if digits == "0000000" else f".{digits[:6]}"

    return SEVENTHS.sub(shorter, value)


def variant(column: ColumnElement[Any]) -> ColumnElement[Any]:
    """A ``sql_variant`` as the text its own type is written as."""

    def written(kind: str, style: str) -> ColumnElement[Any]:
        return func.CONVERT(LONGEST, func.CONVERT(literal_column(kind), column), literal_column(style))

    ways = {
        **dict.fromkeys(
            ("binary", "varbinary"), literal_column("N'0x'").op("+")(written("varbinary(max)", "2"))
        ),
        **{kind: written(kind, "126") for kind in MOMENTS},
        "date": written("date", "23"),
        # sixteen digits: only servers since 2016 know how to write them all
        **dict.fromkeys(("float", "real"), written("float", "2")),
        **dict.fromkeys(("money", "smallmoney"), written("money", "2")),
    }
    return case(
        *((literal_column(f"'{kind}'"), way) for kind, way in ways.items()),
        value=func.SQL_VARIANT_PROPERTY(column, literal_column("'BaseType'")),
        else_=func.CONVERT(LONGEST, column),
    )


class Declared(dictionary.Declared):
    """``decimal(12,2)``, ``varchar(40)``: how its values are asked for and bound. ``sorted_by``: a text's collation."""

    cache_ok = True
    READ_AS = READ_AS

    def __init__(self, declared: str, kind: str, sorted_by: str | None = None) -> None:
        super().__init__(declared, kind)
        self.sorted_by = sorted_by

    def column_expression(self, column: ColumnElement[Any]) -> ColumnElement[Any]:
        if READ_AS[self.kind] is datetime:
            return func.CONVERT(literal_column("varchar(34)"), column, ISO, type_=self)
        if self.kind == "time":
            return func.CONVERT(literal_column("varchar(16)"), column, type_=self)
        if self.kind == ANY:
            return variant(column)
        return func.CONVERT(LONGEST, column) if self.kind in {*OF_MICROSOFT, "json"} else column

    def bind_expression(self, bindvalue: Any) -> ColumnElement[Any]:
        if self.kind in SORTED and self.sorted_by is not None:
            bindvalue = bindvalue.op("COLLATE")(literal_column(self.sorted_by))
        words = KEPT_AS if self.kind == MOVED else self.declared
        return func.CONVERT(literal_column(words), bindvalue, type_=self)

    def bind_processor(self, dialect: Any) -> Callable[[Any], Any] | None:
        if READ_AS[self.kind] is not datetime:
            return None
        # as fine as Python's, but for the two old types, which take a longer fraction for no date at all
        to, digits = OLDER.get(self.kind, ("microseconds", 7))

        def written(value: Any) -> Any:
            if isinstance(value, datetime):
                return value.isoformat(timespec=to)
            if isinstance(value, str):  # as ``iso`` made it, when a page ended there
                return SEVENTHS.sub(lambda found: found[0][: digits + 1] if digits else "", value)
            return value

        return written

    def result_processor(self, dialect: Any, coltype: Any) -> Callable[[Any], Any] | None:
        read = iso if READ_AS[self.kind] is datetime or self.kind == "time" else None
        found: Callable[[Any], Any] | None = single if self.kind == "real" else read
        return None if found is None else lambda value: None if value is None else found(value)


def declared(column: Any) -> Declared | None:
    """A column's type from its row of ``COLUMNS``; None for one DCS does not read."""
    kind = str(column.kind).lower()
    if kind not in READ_AS or column.foreign_ or column.secret is not None or column.own is not None:
        return None
    words, size = kind, int(column.bytes_)
    if kind in ("char", "varchar", "binary", "varbinary"):
        words = f"{kind}({'max' if size == -1 else size})"
    elif kind in ("nchar", "nvarchar"):
        words = f"{kind}({'max' if size == -1 else size // 2})"
    elif kind in ("decimal", "numeric"):
        words = f"{kind}({column.digits},{column.scale})"
    elif kind in ("datetime2", "datetimeoffset", "time"):
        words = f"{kind}({column.scale})"
    elif kind == MOVED:
        words = "rowversion"
    collation = column.sorted_by if kind in SORTED else None
    return Declared(words, kind, collation if collation and COLLATION.fullmatch(collation) else None)


class Catalog(Asked):
    """One schema of the database."""

    ONE = " AND o.name = :name"

    def __init__(self, conn: Connection, space: str, name: str | None = None) -> None:
        super().__init__(conn, name, space=space)
        self.namespace = space

    def tables(self) -> dict[str, tuple[bool, int | None]]:
        return {
            str(r.name): (bool(r.seen), None if r.estimated is None else int(r.estimated))
            for r in self.rows(TABLES)
        }

    def fields(self) -> dict[str, list[Field]]:
        known: frozenset[str] = self.conn.info.get("dcs_columns_say", frozenset())
        if not known:
            known = frozenset({"name", *self.conn.execute(text(KNOWN)).scalars()})
            self.conn.info["dcs_columns_say"] = known
        newer = ", ".join(
            f"{f'c.{name}' if name in known else 'NULL'} AS {said}" for name, said in NEWER.items()
        )
        found: dict[str, list[Field]] = defaultdict(list)
        for r in self.rows(COLUMNS.replace("{newer}", newer)):
            kind = declared(r)
            if kind is not None:
                moved = kind.kind == MOVED or r.made == ROW_START
                found[str(r.name)].append(Field(str(r.field), kind, bool(r.nullable), moved))
        return dict(found)

    def primary(self) -> dict[str, list[str | None]]:
        rows = [r for r in self.rows(INDEXES) if r.first_ and r.unique_]
        return {table: next(iter(keys.values())).columns for table, keys in self.indexed(rows).items()}

    def indexes(self) -> dict[str, dict[str, Indexed]]:
        return self.indexed(r for r in self.rows(INDEXES) if not r.first_)

    def links(self) -> dict[str, dict[str, Link]]:
        return self.linked(self.rows(LINKS))

    def tells_apart(self, field: Field) -> bool:
        return field.type.kind != ANY


__all__ = ["READ_AS", "SPACES", "Catalog", "Declared", "declared", "iso", "variant"]
