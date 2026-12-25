"""What an Oracle schema holds, read from the data dictionary's ``ALL_`` views (ADR-0185 §4), which show a user what it
may read and nothing else: five queries for a whole schema, however many tables.

A column's type is ``Declared``: the server's own words for it, how its values leave the server, and how they go back.
A date is asked for as text (``TO_CHAR``). The driver would make it a Python date-time on this side, which has no year
before 1, no nanoseconds, and forgets the time zone the server keeps with some. A JSON document comes as its text too.
In place of a value above the panel's cap the server sends a few words: a ``CLOB`` or a ``BLOB`` has no small limit
(scanned papers, often), and would be sent, and held in memory, to be thrown away.

Left out: temporary tables, the storage of nested tables and of indexes, the logs of materialised views, a dropped table
in the recycle bin; a column its owner made invisible (it has no place among the others); and one DCS cannot read as a
value: a ``BFILE`` (a file beside the database), a ``VECTOR`` (a model's numbers), an object of the owner's own type, an
``XMLTYPE``.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import Connection, case, func, literal_column
from sqlalchemy.sql.elements import ColumnElement

from dcs_connector_sdk.sql import dictionary
from dcs_connector_sdk.sql.dictionary import Asked, Field, Indexed, Link
from dcs_connector_sdk.sql.values import DEFAULT_MAX_BYTES, LeftOut, Scalar, single

HERE: Final = "SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')"  # the schema the session was set to
TABLES: Final = (
    "SELECT name, kind, estimated FROM ("
    "SELECT t.table_name AS name, t.num_rows AS estimated, "
    "CASE WHEN EXISTS (SELECT 1 FROM all_mviews m WHERE m.owner = t.owner AND m.mview_name = t.table_name) "
    "THEN 'VIEW' ELSE 'TABLE' END AS kind "
    f"FROM all_tables t WHERE t.owner = {HERE} AND t.temporary = 'N' AND t.nested = 'NO' AND t.secondary = 'N' "
    "AND t.dropped = 'NO' AND (t.iot_type IS NULL OR t.iot_type = 'IOT') "
    "AND NOT EXISTS (SELECT 1 FROM all_mview_logs l WHERE l.log_owner = t.owner AND l.log_table = t.table_name) "
    f"UNION ALL SELECT v.view_name, NULL, 'VIEW' FROM all_views v WHERE v.owner = {HERE}"
    ") WHERE name IS NOT NULL"
)
COLUMNS: Final = (
    "SELECT name, field, kind, made_by, bytes_, chars, counted, digits, scale, nullable, place FROM ("
    "SELECT c.table_name AS name, c.column_name AS field, c.data_type AS kind, c.data_type_owner AS made_by, "
    "c.data_length AS bytes_, c.char_length AS chars, c.char_used AS counted, c.data_precision AS digits, "
    "c.data_scale AS scale, c.nullable AS nullable, c.column_id AS place "
    f"FROM all_tab_columns c WHERE c.owner = {HERE} AND c.column_id IS NOT NULL) WHERE name IS NOT NULL"
)
KEYS: Final = (
    "SELECT name, index_name, kind, unique_, field, place FROM ("
    "SELECT k.table_name AS name, k.constraint_name AS index_name, k.constraint_type AS kind, 1 AS unique_, "
    "c.column_name AS field, c.position AS place FROM all_constraints k JOIN all_cons_columns c "
    "ON c.owner = k.owner AND c.constraint_name = k.constraint_name "
    f"WHERE k.owner = {HERE} AND k.constraint_type IN ('P', 'U') AND k.status = 'ENABLED' "
    "AND k.validated = 'VALIDATED') WHERE name IS NOT NULL"
)
INDEXES: Final = (
    "SELECT name, index_name, unique_, field, place FROM ("
    "SELECT i.table_name AS name, i.index_name AS index_name, "
    "CASE i.uniqueness WHEN 'UNIQUE' THEN 1 ELSE 0 END AS unique_, c.column_name AS field, "
    "c.column_position AS place FROM all_indexes i JOIN all_ind_columns c "
    "ON c.index_owner = i.owner AND c.index_name = i.index_name "
    f"WHERE i.table_owner = {HERE} AND i.status <> 'UNUSABLE') WHERE name IS NOT NULL"
)
LINKS: Final = (
    "SELECT name, link_name, field, other_schema, other_table, other_field, place FROM ("
    "SELECT k.table_name AS name, k.constraint_name AS link_name, c.column_name AS field, "
    "CASE WHEN r.owner = k.owner THEN NULL ELSE r.owner END AS other_schema, r.table_name AS other_table, "
    "o.column_name AS other_field, c.position AS place FROM all_constraints k "
    "JOIN all_constraints r ON r.owner = k.r_owner AND r.constraint_name = k.r_constraint_name "
    "JOIN all_cons_columns c ON c.owner = k.owner AND c.constraint_name = k.constraint_name "
    "JOIN all_cons_columns o ON o.owner = r.owner AND o.constraint_name = r.constraint_name "
    f"AND o.position = c.position WHERE k.owner = {HERE} AND k.constraint_type = 'R') WHERE name IS NOT NULL"
)

UNREAD: Final = frozenset({"bfile", "vector", "xmltype", "sdo_geometry"})
SIZES: Final = re.compile(r"\(\d+\)")  # the numbers inside ``timestamp(6) with time zone``
MADE_UP: Final = re.compile(r"\.(\d{6})(\d{3})")

# How each type is read. One not here is read as its text or its bytes, and is no cursor.
READ_AS: Final[Mapping[str, type[Any]]] = {
    "whole number": int,
    **dict.fromkeys(("number", "float"), Decimal),
    **dict.fromkeys(("binary_float", "binary_double"), float),
    **dict.fromkeys(
        ("date", "timestamp", "timestamp with time zone", "timestamp with local time zone"), datetime
    ),
    **dict.fromkeys(
        ("varchar2", "nvarchar2", "char", "nchar", "long", "clob", "nclob", "rowid", "urowid"), str
    ),
    **dict.fromkeys(("interval day to second", "interval year to month"), str),
    **dict.fromkeys(("raw", "long raw", "blob"), bytes),
    "boolean": bool,
}

UTC: Final = "+00:00"
SECOND: Final = 'SYYYY-MM-DD"T"HH24:MI:SS'  # the year with its sign: a minus, or a space
# For each type the server writes as text: the function that reads such a text again, and its format.
DATES: Final[Mapping[str, tuple[str, str]]] = {
    "date": ("TO_DATE", SECOND),
    "timestamp": ("TO_TIMESTAMP", f"{SECOND}.FF9"),
    "timestamp with time zone": ("TO_TIMESTAMP_TZ", f"{SECOND}.FF9TZH:TZM"),
    "timestamp with local time zone": ("TO_TIMESTAMP", f"{SECOND}.FF9"),  # in the session's zone: UTC
}
INTERVALS: Final[Mapping[str, str]] = {
    "interval day to second": "TO_DSINTERVAL",
    "interval year to month": "TO_YMINTERVAL",
}
LEFT_OUT: Final = "DCS left this value out: it is larger than was asked for"
# For each type without a small limit: those words as a value of it.
LARGE: Final[Mapping[str, str]] = {
    **dict.fromkeys(("clob", "json"), f"TO_CLOB('{LEFT_OUT}')"),
    "nclob": f"TO_NCLOB('{LEFT_OUT}')",
    "blob": f"TO_BLOB(HEXTORAW('{LEFT_OUT.encode().hex()}'))",
}
DAYS: Final = re.compile(r"([+-])0*(\d+) (\d+):(\d+):(\d+)(?:\.(\d+))?")
YEARS: Final = re.compile(r"([+-])0*(\d+)-(\d+)")


def iso(text: str) -> str:
    """The server's date-time as Python writes one: no fraction where there is none, six digits, and nine only where the
    last three say something."""

    def shorter(found: re.Match[str]) -> str:
        if found[2] != "000":
            return found[0]
        return "" if found[1] == "000000" else f".{found[1]}"

    return MADE_UP.sub(shorter, text.strip())


def interval(text: str) -> str:
    """``+000000003 04:05:06.500000000`` as ``P3DT4H5M6.5S``, ``-000000001-02`` as ``-P1Y2M``."""
    if found := YEARS.fullmatch(text):
        parts = [(found[2], "Y"), (found[3], "M")]
        date, clock = "".join(f"{int(n)}{unit}" for n, unit in parts if int(n)), ""
        nothing = "P0M"
    elif found := DAYS.fullmatch(text):
        date = f"{int(found[2])}D" if int(found[2]) else ""
        fraction = (found[6] or "").rstrip("0")
        seconds = f"{int(found[5])}.{fraction}" if fraction else str(int(found[5]))
        clock = "".join(
            f"{n}{unit}"
            for n, unit in ((str(int(found[3])), "H"), (str(int(found[4])), "M"), (seconds, "S"))
            if n != "0"
        )
        nothing = "PT0S"
    else:
        return text
    if not date and not clock:
        return nothing
    return f"{'-' if found[1] == '-' else ''}P{date}{'T' if clock else ''}{clock}"


def document(text: str) -> Scalar:
    """A JSON document's text as DCS keeps one: that text, or the one value it is."""
    if text[:1] in ('"', "t", "f", "n"):  # text, true, false, null
        found: str | bool | None = json.loads(text)
        return found
    return text if text[:1] in ("{", "[") or any(c in text for c in ".eE") else int(text)


def _large(value: Any) -> Any:
    return LeftOut() if value in (LEFT_OUT, LEFT_OUT.encode()) else value


def _document(text: str) -> Any:
    return LeftOut() if text == LEFT_OUT else document(text)


class Declared(dictionary.Declared):
    """``NUMBER(12,2)``, ``TIMESTAMP(6) WITH TIME ZONE``: how its values are asked for and bound. ``largest``: the bytes
    of a value DCS keeps."""

    cache_ok = True
    READ_AS = READ_AS

    def __init__(self, declared: str, kind: str, largest: int = DEFAULT_MAX_BYTES) -> None:
        super().__init__(declared, kind)
        self.largest = largest

    def column_expression(self, column: ColumnElement[Any]) -> ColumnElement[Any]:
        if self.kind in LARGE:
            if self.kind == "json":
                column = func.JSON_SERIALIZE(column.op("RETURNING")(literal_column("CLOB")), type_=self)
            # The server counts characters, of a byte at the least each, or bytes, which DCS keeps as two digits each
            most = self.largest // 2 if self.kind == "blob" else self.largest
            above = func.LENGTH(column) > literal_column(str(most))
            return case((above, literal_column(LARGE[self.kind], type_=self)), else_=column)
        if self.kind in DATES:
            return func.TO_CHAR(column, literal_column(f"'{DATES[self.kind][1]}'"), type_=self)
        return func.TO_CHAR(column, type_=self) if self.kind in INTERVALS else column

    def bind_expression(self, bindvalue: Any) -> ColumnElement[Any]:
        if self.kind in DATES:
            reads, written = DATES[self.kind]
            return func.__getattr__(reads)(bindvalue, literal_column(f"'{written}'"), type_=self)
        if self.kind in INTERVALS:
            return func.__getattr__(INTERVALS[self.kind])(bindvalue, type_=self)
        return bindvalue  # type: ignore[no-any-return]

    def bind_processor(self, dialect: Any) -> Callable[[Any], Any] | None:
        if self.kind not in DATES:
            return None
        whole = self.kind == "date"  # to the second
        local = self.kind == "timestamp with local time zone"  # the session's zone is UTC

        def text(value: Any) -> Any:
            if isinstance(value, datetime):
                value = value.isoformat(timespec="seconds" if whole else "microseconds")
            return value.removesuffix(UTC) if local and isinstance(value, str) else value

        return text

    def result_processor(self, dialect: Any, coltype: Any) -> Callable[[Any], Any] | None:
        read: Callable[[Any], Any] | None = None
        if self.kind == "timestamp with local time zone":
            read = _utc
        elif self.kind in DATES:
            read = iso
        elif self.kind in INTERVALS:
            read = interval
        elif self.kind == "whole number":
            read = int
        elif self.kind == "binary_float":
            read = single
        elif self.kind in LARGE:
            read = _document if self.kind == "json" else _large
        if read is None:
            return None
        found = read
        return lambda value: None if value is None else found(value)

    def get_dbapi_type(self, dbapi: Any) -> Any:
        """What a value of a key is bound as, where the driver's own choice would lose some of it: text outside the
        database's character set, a number wider than its own."""
        return {
            "nvarchar2": dbapi.DB_TYPE_NVARCHAR,
            "nchar": dbapi.DB_TYPE_NVARCHAR,
            "binary_double": dbapi.DB_TYPE_BINARY_DOUBLE,
            "binary_float": dbapi.DB_TYPE_BINARY_FLOAT,  # 0.1 is another number in eight bytes than in four
        }.get(self.kind)


def _utc(text: str) -> str:
    return f"{iso(text)}{UTC}"


def declared(column: Any, largest: int = DEFAULT_MAX_BYTES) -> Declared:
    """A column's type from its row of ``COLUMNS``."""
    words = str(column.kind)
    kind = SIZES.sub("", words).lower()
    if kind == "number":
        if column.scale is not None and int(column.scale) <= 0:
            kind = "whole number"
        if column.digits is not None:
            words = f"NUMBER({column.digits}{f',{column.scale}' if column.scale else ''})"
        elif kind == "whole number":
            words = "INTEGER"
    elif kind in ("varchar2", "nvarchar2", "char", "nchar"):
        counted = " CHAR" if column.counted == "C" and not kind.startswith("n") else ""
        words = f"{words}({column.chars if counted or kind.startswith('n') else column.bytes_}{counted})"
    elif kind == "raw":
        words = f"RAW({column.bytes_})"
    return Declared(words, kind, largest)


class Catalog(Asked):
    """The schema the session was set to (one schema is one source: there is none to name)."""

    ONE = " AND name = :name"

    def __init__(self, conn: Connection, name: str | None = None, largest: int = DEFAULT_MAX_BYTES) -> None:
        super().__init__(conn, name)
        self.largest = largest

    def tables(self) -> dict[str, tuple[bool, int | None]]:
        return {
            str(r.name): (r.kind == "VIEW", None if r.estimated is None else int(r.estimated))
            for r in self.rows(TABLES)
        }

    def fields(self) -> dict[str, list[Field]]:
        found: dict[str, list[Field]] = defaultdict(list)
        tables = self.tables()
        for r in self.rows(COLUMNS):
            kind = declared(r, self.largest)
            if r.name in tables and r.made_by is None and kind.kind not in UNREAD:
                found[str(r.name)].append(Field(str(r.field), kind, r.nullable == "Y"))
        return dict(found)

    def primary(self) -> dict[str, list[str | None]]:
        rows = [r for r in self.rows(KEYS) if r.kind == "P"]
        return {table: next(iter(keys.values())).columns for table, keys in self.indexed(rows).items()}

    def indexes(self) -> dict[str, dict[str, Indexed]]:
        found = self.indexed(self.rows(INDEXES))
        for table, keys in self.indexed(r for r in self.rows(KEYS) if r.kind == "U").items():
            found.setdefault(table, {}).update(keys)
        return found

    def links(self) -> dict[str, dict[str, Link]]:
        return self.linked(self.rows(LINKS))


__all__ = ["READ_AS", "Catalog", "Declared", "declared", "document", "interval", "iso"]
