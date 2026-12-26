"""What a database holds (ADR-0152 §5): its tables and views, their columns, keys and foreign keys, the engine's row
estimates and the columns a sync could read changes by.

Reflection goes through SQLAlchemy's inspector, a schema at a time (``get_multi_*``: a few queries per schema, not a
few per table). System schemas are left out, and so are tables whose stream names would clash (``naming``). A
cursor is only proposed (``cursor_candidates``): the owner confirms one. Candidates are the columns the engine itself
moves on every change (MySQL's ``ON UPDATE CURRENT_TIMESTAMP``, SQL Server's ``rowversion``: ``Hints``), then date-time
columns named like a last change, not-null and indexed ones first.

An engine's package may read its own catalog instead of the inspector (``Catalogue``; MySQL's does, ADR-0171).

Nothing here reads a row: estimates come from the engine's statistics, never a ``COUNT(*)``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import Connection, inspect
from sqlalchemy.engine.interfaces import (
    ReflectedColumn,
    ReflectedForeignKeyConstraint,
    ReflectedIndex,
    ReflectedPrimaryKeyConstraint,
    ReflectedUniqueConstraint,
)
from sqlalchemy.engine.reflection import Inspector, ObjectKind

from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.state import CursorKind
from dcs_connector_sdk.types import ColumnInfo, ForeignKeyInfo, StreamDescriptor

MAX_TABLES = 5_000  # a discovery's answer stays bounded; the rest is said (``too_many_tables``)

# Column names (lower case, letters and digits only) that say "when this row last changed".
CURSOR_NAMES = frozenset(
    {
        "updatedat", "updatedon", "updated", "updatetime", "updatedate", "updateddate", "updatedtime",
        "lastupdated", "lastupdate", "lastupdatedat", "lastupdatedate", "lastupdatetime",
        "modifiedat", "modifiedon", "modified", "modifieddate", "modifiedtime", "modifydate", "modifytime",
        "lastmodified", "lastmodifiedat", "lastmodifieddate", "lastmodifiedtime", "datemodified", "dateupdated",
        "changedat", "changedon", "changed", "lastchanged", "lastchangedat", "mtime", "rowversion", "rowver",
    }
)  # fmt: skip
_LETTERS = re.compile(r"[^a-z0-9]")
Place = tuple[str | None, str]  # a table: its namespace and its name


class Catalogue(Protocol):
    """What discovery and reading ask of a database: SQLAlchemy's ``Inspector``, or a package's own answer to it."""

    def get_table_names(self, schema: str | None = None) -> list[str]: ...
    def get_view_names(self, schema: str | None = None) -> list[str]: ...
    def get_multi_columns(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.TABLE
    ) -> dict[Place, list[ReflectedColumn]]: ...
    def get_multi_pk_constraint(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.TABLE
    ) -> dict[Place, ReflectedPrimaryKeyConstraint]: ...
    def get_multi_unique_constraints(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedUniqueConstraint]]: ...
    def get_multi_indexes(self, schema: str | None = None) -> dict[Place, list[ReflectedIndex]]: ...
    def get_multi_foreign_keys(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedForeignKeyConstraint]]: ...


@dataclass(frozen=True)
class Hints:
    """What an engine says beyond the inspector, per table: columns the engine moves on every change, indexed columns
    (an index's first column), and tables discovery leaves out because another reads them (Postgres's partitions,
    read through their parent)."""

    moved_by_engine: Mapping[str, frozenset[str]] = field(default_factory=dict)  # table → columns
    indexed: Mapping[str, frozenset[str]] = field(default_factory=dict)
    hidden: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Discovery:
    tables: tuple[
        StreamDescriptor, ...
    ]  # a table's key is its ``primary_key``: the primary key, else a not-null
    # unique index, else empty
    left_out: int = 0  # tables whose names clash, or past ``MAX_TABLES``


def identifies(columns: Sequence[str | None], options: Mapping[str, Any]) -> bool:
    """Whether a unique index of ``columns`` (None: an expression) tells every row of its table from the others: not
    one over an expression, whose columns alone repeat, nor a partial one, nor one whose build failed."""
    partial = (v for k, v in options.items() if k.endswith(("_where", "_invalid")))
    return bool(columns) and None not in columns and all(v is None for v in partial)


def python_type(column_type: Any) -> type[Any] | None:
    """The Python type a reflected column binds, if SQLAlchemy knows one (``object``: it does not)."""
    try:
        found = column_type.python_type
    except NotImplementedError:  # a dialect's type that says so the older way
        return None
    return found if isinstance(found, type) and found is not object else None


def cursor_kind(column_type: Any) -> CursorKind | None:
    """How a cursor in this column compares (``state.CursorKind``); None: it cannot be a cursor."""
    found = python_type(column_type)
    if found in (datetime, date):
        return "datetime"
    if found is int:
        return "integer"
    if found in (Decimal, float):
        return "number"
    if found is bytes:
        return "string"  # rowversion: fixed-width binary, compared as its hex
    return None


def _declared(column_type: Any) -> str:
    try:
        return str(column_type)[:200]
    except Exception:  # noqa: BLE001 - a dialect type that cannot print itself
        return type(column_type).__name__


def candidates(
    columns: Iterable[ColumnInfo],
    moved_by_engine: frozenset[str] = frozenset(),
    indexed: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Cursor candidates in the order S-04 offers them."""
    ranked: list[tuple[int, int, int, str]] = []
    for column in columns:
        named = _LETTERS.sub("", column.name.lower()) in CURSOR_NAMES
        engine = column.name in moved_by_engine
        if column.cursor is None or not (named or engine):
            continue
        ranked.append(
            (0 if engine else 1, 1 if column.nullable else 0, 0 if column.name in indexed else 1, column.name)
        )
    return tuple(name for *_, name in sorted(ranked))


def _key(
    primary: Sequence[str], uniques: Iterable[Sequence[str]], columns: Mapping[str, ReflectedColumn]
) -> tuple[str, ...]:
    if primary:
        return tuple(primary)
    usable = [tuple(u) for u in uniques if u and all(c in columns and not columns[c]["nullable"] for c in u)]
    return min(usable, key=lambda u: (len(u), u)) if usable else ()


def view_names(catalogue: Catalogue, namespace: str | None) -> list[str]:
    """A namespace's views. A materialised one is a view too: SQLAlchemy names those apart, for the engines that have
    them."""
    names = list(catalogue.get_view_names(schema=namespace))
    if isinstance(catalogue, Inspector):
        with suppress(NotImplementedError):
            names += catalogue.get_materialized_view_names(schema=namespace)
    return names


def discover(
    conn: Connection,
    *,
    namespaces: Sequence[str | None],
    default_namespaces: Iterable[str] = (),
    estimates: Mapping[tuple[str | None, str], int] | None = None,
    hints: Mapping[str | None, Hints] | None = None,
    catalogue: Catalogue | None = None,
) -> Discovery:
    """The tables and views of ``namespaces`` (``[None]``: the connection's own database)."""
    inspector: Catalogue = inspect(conn) if catalogue is None else catalogue
    defaults = tuple(default_namespaces)
    found: list[StreamDescriptor] = []
    for namespace in namespaces:
        views = set(view_names(inspector, namespace))
        columns = inspector.get_multi_columns(schema=namespace, kind=ObjectKind.ANY)
        primary = inspector.get_multi_pk_constraint(schema=namespace, kind=ObjectKind.ANY)
        uniques = inspector.get_multi_unique_constraints(schema=namespace)
        indexes = inspector.get_multi_indexes(schema=namespace)
        foreign = inspector.get_multi_foreign_keys(schema=namespace)
        hint = (hints or {}).get(namespace, Hints())
        for (_, table), cols in sorted(columns.items(), key=lambda item: item[0][1]):
            if table in hint.hidden:
                continue
            by_name = {c["name"]: c for c in cols}
            unique_sets = [u["column_names"] for u in uniques.get((namespace, table), [])]
            table_indexes = indexes.get((namespace, table), [])
            unique_sets += [
                [str(c) for c in i["column_names"]]
                for i in table_indexes
                if i.get("unique") and identifies(i["column_names"], i.get("dialect_options", {}))
            ]
            indexed = {
                i["column_names"][0] for i in table_indexes if i["column_names"] and i["column_names"][0]
            } | set(hint.indexed.get(table, frozenset()))
            pk = primary.get((namespace, table))
            key = _key(pk["constrained_columns"] if pk else [], unique_sets, by_name)
            moved = frozenset(hint.moved_by_engine.get(table, frozenset()))
            infos = tuple(
                ColumnInfo(c["name"], _declared(c["type"]), bool(c["nullable"]), cursor_kind(c["type"]))
                for c in cols
            )
            cursors = candidates(infos, moved, frozenset(indexed))
            # To SQLAlchemy, a schema that is not named is the one names are looked for in; to our own catalogues it is
            # the table's.
            unnamed = defaults[0] if catalogue is None and namespace is not None and defaults else None
            found.append(
                StreamDescriptor(
                    name=stream_name(namespace, table, defaults),
                    title=table if namespace is None else f"{namespace}.{table}",
                    primary_key=key,
                    cursor_field=None,  # the owner's choice, among ``cursor_candidates``
                    supports_incremental=bool(key and cursors),
                    estimated_rows=(estimates or {}).get((namespace, table)),
                    namespace=namespace,
                    table=table,
                    kind="view" if table in views else "table",
                    columns=infos,
                    foreign_keys=tuple(
                        ForeignKeyInfo(
                            tuple(fk["constrained_columns"]),
                            fk.get("referred_schema") or unnamed,
                            fk["referred_table"],
                            tuple(fk["referred_columns"]),
                        )
                        for fk in foreign.get((namespace, table), [])
                    ),
                    cursor_candidates=cursors,
                )
            )
    clash = clashing([t.name for t in found])
    kept = [t for t in found if t.name not in clash]
    return Discovery(tuple(kept[:MAX_TABLES]), len(found) - len(kept[:MAX_TABLES]))
