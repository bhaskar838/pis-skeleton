"""A database's own account of what it holds, read by an engine's package instead of SQLAlchemy's inspector (ADR-0171
§4, ADR-0185): a few queries for a whole namespace, however many tables, by a user who may only read.

``Dictionary`` is what discovery and reading ask (``discovery.Catalogue``) over what an engine's package says of one
namespace: ``tables``, ``fields``, ``primary``, ``indexes`` and ``links``. A column's type is ``Declared``: the server's
own words for it, and the Python type the driver reads it as; nothing of SQLAlchemy's stands between the two.

``Asked`` is one whose package asks in SQL: its queries name their parts alike (``name`` the table, ``field`` the
column, ``place`` its order), and are asked once."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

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


class Declared(UserDefinedType[Any]):
    """A column's type in the server's words (``int unsigned``, ``enum('new','paid')``). ``kind`` is the word that says
    how the driver reads it (``READ_AS``): one not there is read as its text or its bytes, and is no cursor."""

    cache_ok = True
    READ_AS: ClassVar[Mapping[str, type[Any]]] = {}

    def __init__(self, declared: str, kind: str) -> None:
        self.declared, self.kind = declared, kind

    def get_col_spec(self, **_: Any) -> str:
        return self.declared

    @property
    def python_type(self) -> type[Any]:
        found = self.READ_AS.get(self.kind)
        if found is None:
            raise NotImplementedError
        return found


@dataclass(frozen=True)
class Field:
    name: str
    type: Declared
    nullable: bool
    moved: bool = False  # by the server, on every change of its row


@dataclass(frozen=True)
class Indexed:
    """An index's columns in order. None is an expression, or a column DCS does not read: an index with one identifies
    no row DCS could tell from another."""

    unique: bool
    columns: list[str | None] = field(default_factory=list)


@dataclass(frozen=True)
class Link:
    """A foreign key. ``other_schema`` is None for the namespace it is in."""

    other_schema: str | None
    other_table: str
    columns: list[str] = field(default_factory=list)
    other_columns: list[str] = field(default_factory=list)


class Dictionary:
    """One namespace of a database (``namespace`` None: the only one its source has)."""

    namespace: str | None = None

    # -- what an engine's package says ---------------------------------------------------------------------------

    def tables(self) -> Mapping[str, tuple[bool, int | None]]:
        """Each table or view: whether it is a view, and how many rows the server thinks it has."""
        raise NotImplementedError

    def fields(self) -> Mapping[str, list[Field]]:
        """Each table's columns, in its own order."""
        raise NotImplementedError

    def primary(self) -> Mapping[str, list[str | None]]:
        """The columns of each table's primary key, in the key's order."""
        raise NotImplementedError

    def indexes(self) -> Mapping[str, Mapping[str, Indexed]]:
        """Each table's other indexes, and what else holds its rows apart, by name."""
        raise NotImplementedError

    def links(self) -> Mapping[str, Mapping[str, Link]]:
        raise NotImplementedError

    # -- as discovery asks ---------------------------------------------------------------------------------------

    def get_table_names(self, schema: str | None = None) -> list[str]:
        return sorted(name for name, (view, _) in self.tables().items() if not view)

    def get_view_names(self, schema: str | None = None) -> list[str]:
        return sorted(name for name, (view, _) in self.tables().items() if view)

    def get_multi_columns(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.ANY
    ) -> dict[Place, list[ReflectedColumn]]:
        return {
            (self.namespace, table): [
                {"name": f.name, "type": f.type, "nullable": f.nullable, "default": None} for f in fields
            ]
            for table, fields in self.fields().items()
        }

    def get_multi_pk_constraint(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.ANY
    ) -> dict[Place, ReflectedPrimaryKeyConstraint]:
        return {
            (self.namespace, table): {
                "name": None,
                "constrained_columns": [c for c in columns if c is not None],
            }
            for table, columns in self.primary().items()
            if columns and None not in columns
        }

    def get_multi_unique_constraints(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedUniqueConstraint]]:
        return {}  # each is among the indexes

    def get_multi_indexes(self, schema: str | None = None) -> dict[Place, list[ReflectedIndex]]:
        return {
            (self.namespace, table): [
                {"name": name, "unique": index.unique, "column_names": index.columns}
                for name, index in indexes.items()
            ]
            for table, indexes in self.indexes().items()
        }

    def get_multi_foreign_keys(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedForeignKeyConstraint]]:
        return {
            (self.namespace, table): [
                {
                    "name": name,
                    "constrained_columns": link.columns,
                    "referred_schema": link.other_schema,
                    "referred_table": link.other_table,
                    "referred_columns": link.other_columns,
                }
                for name, link in links.items()
            ]
            for table, links in self.links().items()
        }

    # -- as reading asks -----------------------------------------------------------------------------------------

    def table(self, name: str) -> Table:
        """``name`` to ``SELECT`` from, with the keys the server keeps. Every name is quoted: a word one release
        reserves was a column of the one before."""
        fields = self.fields().get(name)
        if not fields:
            raise NoSuchTableError(name)
        columns = [Column(quoted_name(f.name, quote=True), f.type, nullable=f.nullable) for f in fields]
        space = None if self.namespace is None else quoted_name(self.namespace, quote=True)
        table = Table(quoted_name(name, quote=True), MetaData(), *columns, schema=space)
        key = _whole(self.primary().get(name, []))
        if key:
            table.append_constraint(PrimaryKeyConstraint(*key))
        for index_name, index in self.indexes().get(name, {}).items():
            parts = _whole(index.columns)
            if index.unique and parts:
                Index(index_name, *(table.columns[p] for p in parts), unique=True)
        return table


class Asked(Dictionary):
    """What the engine's own catalog answers, kept: a connector's session is short, and its database does not change
    shape while a table is read. ``name``: one table's alone, as reading asks."""

    ONE: ClassVar[str]  # what ends a query that is about one table: `` AND TABLE_NAME = :name``

    def __init__(self, conn: Connection, name: str | None = None, **given: Any) -> None:
        """``given``: what else its queries ask with."""
        self.conn, self.name, self.given = conn, name, given
        self._kept: dict[str, list[Any]] = {}

    def rows(self, query: str) -> list[Any]:
        """``query``'s rows, a table's in its own order. Some servers find ``Orders`` for ``orders``: names are compared
        again here."""
        if query not in self._kept:
            if self.name is None:
                rows = list(self.conn.execute(text(query), self.given))
            else:
                asked = self.conn.execute(text(query + self.ONE), {"name": self.name, **self.given})
                rows = [r for r in asked if r.name == self.name]
            if rows and hasattr(rows[0], "place"):
                rows.sort(key=lambda r: int(r.place))
            self._kept[query] = rows
        return self._kept[query]

    def tells_apart(self, field: Field) -> bool:
        """Whether rows can be told apart, and put in order, by a column as DCS reads it."""
        return True

    def indexed(self, rows: Iterable[Any]) -> dict[str, dict[str, Indexed]]:
        """Indexes from a row for each of their columns: ``index_name`` and ``unique_``."""
        found: dict[str, dict[str, Indexed]] = defaultdict(dict)
        read = {
            (table, f.name) for table, fields in self.fields().items() for f in fields if self.tells_apart(f)
        }
        for r in rows:
            index = found[str(r.name)].setdefault(str(r.index_name), Indexed(bool(int(r.unique_))))
            index.columns.append(str(r.field) if (r.name, r.field) in read else None)
        return dict(found)

    def linked(self, rows: Iterable[Any]) -> dict[str, dict[str, Link]]:
        """Foreign keys from a row for each of their columns: ``link_name``, and ``other_schema`` (null: this one),
        ``other_table`` and ``other_field``."""
        found: dict[str, dict[str, Link]] = defaultdict(dict)
        for r in rows:
            other = None if r.other_schema is None else str(r.other_schema)
            link = found[str(r.name)].setdefault(str(r.link_name), Link(other, str(r.other_table)))
            link.columns.append(str(r.field))
            link.other_columns.append(str(r.other_field))
        return dict(found)


class Spaces:
    """The dictionaries of a source with several namespaces, as one ``discovery.Catalogue``: ``of`` gives a
    namespace's, once."""

    def __init__(self, of: Callable[[str], Dictionary]) -> None:
        self._of, self._kept = of, dict[str, Dictionary]()

    def of(self, schema: str | None) -> Dictionary:
        if schema is None:
            raise ValueError("a table of this source is in a namespace")
        if schema not in self._kept:
            self._kept[schema] = self._of(schema)
        return self._kept[schema]

    def get_table_names(self, schema: str | None = None) -> list[str]:
        return self.of(schema).get_table_names()

    def get_view_names(self, schema: str | None = None) -> list[str]:
        return self.of(schema).get_view_names()

    def get_multi_columns(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.ANY
    ) -> dict[Place, list[ReflectedColumn]]:
        return self.of(schema).get_multi_columns()

    def get_multi_pk_constraint(
        self, schema: str | None = None, *, kind: ObjectKind = ObjectKind.ANY
    ) -> dict[Place, ReflectedPrimaryKeyConstraint]:
        return self.of(schema).get_multi_pk_constraint()

    def get_multi_unique_constraints(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedUniqueConstraint]]:
        return self.of(schema).get_multi_unique_constraints()

    def get_multi_indexes(self, schema: str | None = None) -> dict[Place, list[ReflectedIndex]]:
        return self.of(schema).get_multi_indexes()

    def get_multi_foreign_keys(
        self, schema: str | None = None
    ) -> dict[Place, list[ReflectedForeignKeyConstraint]]:
        return self.of(schema).get_multi_foreign_keys()


def _whole(columns: list[str | None]) -> list[str]:
    """The columns, or none when DCS cannot read every one of them."""
    named = [c for c in columns if c is not None]
    return named if len(named) == len(columns) else []


__all__ = ["Asked", "Declared", "Dictionary", "Field", "Indexed", "Link", "Spaces"]
