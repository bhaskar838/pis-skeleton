"""``Dictionary`` (ADR-0185): what an engine's package says of one namespace, as discovery and reading ask for it. The
engines' own answers are tested with their connectors."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import Connection, create_engine, select, text
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.sql.elements import quoted_name

from dcs_connector_sdk.sql import dictionary
from dcs_connector_sdk.sql.dictionary import Asked, Dictionary, Field, Indexed, Link, Spaces
from dcs_connector_sdk.sql.discovery import Hints, cursor_kind, discover, python_type


class Declared(dictionary.Declared):
    cache_ok = True
    READ_AS = {"number": Decimal, "date": datetime, "text": str}  # noqa: RUF012 - as each engine's is


NUMBER, DATE, TEXT, SHAPE = (Declared(k.upper(), k) for k in ("number", "date", "text", "shape"))


class Shop(Dictionary):
    """A shop whose lines refer to its orders, and to another namespace's currencies."""

    def __init__(self, namespace: str | None) -> None:
        self.namespace = namespace

    def tables(self) -> Mapping[str, tuple[bool, int | None]]:
        return {"ORDERS": (False, 40), "LINES": (False, None), "BIG": (True, None), "BARE": (False, 0)}

    def fields(self) -> Mapping[str, list[Field]]:
        return {
            "ORDERS": [Field("ID", NUMBER, nullable=False), Field("UPDATED_AT", DATE, nullable=False)],
            "LINES": [
                Field("ORDER_ID", NUMBER, nullable=False),
                Field("LINE", NUMBER, nullable=False),
                Field("AT", SHAPE, nullable=True),
            ],
            "BIG": [Field("ID", NUMBER, nullable=False)],
            "BARE": [],
        }

    def primary(self) -> Mapping[str, list[str | None]]:
        return {"ORDERS": ["ID"], "BIG": [None]}  # a key over a column DCS does not read is no key

    def indexes(self) -> Mapping[str, Mapping[str, Indexed]]:
        return {
            "ORDERS": {"RECENT": Indexed(False, ["UPDATED_AT"])},
            "LINES": {
                "ONE": Indexed(True, ["ORDER_ID", "LINE"]),
                "FOLDED": Indexed(True, ["LINE", None]),
            },
        }

    def links(self) -> Mapping[str, Mapping[str, Link]]:
        return {
            "LINES": {
                "OF": Link(None, "ORDERS", ["ORDER_ID"], ["ID"]),
                "IN": Link("MONEY", "CURRENCIES", ["LINE"], ["CODE"]),
            }
        }


@pytest.mark.parametrize("namespace", [None, "SHOP"])
def test_discovery_reads_what_the_package_says(namespace: str | None) -> None:
    with create_engine("sqlite://").connect() as conn:
        found = discover(
            conn,
            namespaces=[namespace],
            estimates={(namespace, "ORDERS"): 40},
            hints={namespace: Hints()},
            catalogue=Shop(namespace),
        )
    tables = {t.table: t for t in found.tables}
    assert {n: t.kind for n, t in tables.items()} == {
        "ORDERS": "table",
        "LINES": "table",
        "BIG": "view",
        "BARE": "table",
    }
    orders, lines = tables["ORDERS"], tables["LINES"]
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("ID",),
        ("UPDATED_AT",),
        40,
    )
    assert (lines.primary_key, tables["BIG"].primary_key) == (("ORDER_ID", "LINE"), ())
    assert [(k.columns, k.referred_namespace, k.referred_table) for k in lines.foreign_keys] == [
        (("ORDER_ID",), None, "ORDERS"),
        (("LINE",), "MONEY", "CURRENCIES"),
    ]
    assert [(c.name, c.declared, c.nullable, c.cursor) for c in lines.columns] == [
        ("ORDER_ID", "NUMBER", False, "number"),
        ("LINE", "NUMBER", False, "number"),
        ("AT", "SHAPE", True, None),
    ]


def test_a_table_is_read_by_the_keys_the_server_keeps() -> None:
    orders = Shop("SHOP").table("ORDERS")
    assert [c.name for c in orders.primary_key.columns] == ["ID"]
    assert str(select(orders)) == (
        'SELECT "SHOP"."ORDERS"."ID", "SHOP"."ORDERS"."UPDATED_AT" \nFROM "SHOP"."ORDERS"'
    )
    lines = Shop(None).table("LINES")
    assert not lines.primary_key.columns
    assert [(i.name, [c.name for c in i.columns]) for i in lines.indexes] == [("ONE", ["ORDER_ID", "LINE"])]
    assert isinstance(lines.name, quoted_name) and lines.name.quote  # whatever word it is
    assert not Shop(None).table("BIG").primary_key.columns


@pytest.mark.parametrize("name", ["NOWHERE", "BARE"])
def test_a_table_without_a_column_dcs_reads_is_not_there(name: str) -> None:
    with pytest.raises(NoSuchTableError):
        Shop(None).table(name)


def test_a_type_says_what_the_driver_makes_of_it() -> None:
    assert (python_type(NUMBER), cursor_kind(DATE), str(TEXT)) == (Decimal, "datetime", "TEXT")
    assert (python_type(SHAPE), cursor_kind(SHAPE), str(SHAPE)) == (None, None, "SHAPE")


INDEXES = "SELECT name, index_name, unique_, field, place FROM indexes_ WHERE true"
LINKS = "SELECT name, link_name, field, other_schema, other_table, other_field, place FROM links_ WHERE true"


class Kept(Asked):
    """An engine whose catalog lies in two tables, on a server that finds ``ORDERS`` for ``orders``."""

    ONE = " AND name = :name COLLATE NOCASE"

    def fields(self) -> Mapping[str, list[Field]]:
        return {
            "orders": [Field("a", NUMBER, nullable=False), Field("b", NUMBER, nullable=False)],
            "ORDERS": [Field("a", NUMBER, nullable=False)],
        }

    def indexes(self) -> Mapping[str, Mapping[str, Indexed]]:
        return self.indexed(self.rows(INDEXES))

    def links(self) -> Mapping[str, Mapping[str, Link]]:
        return self.linked(self.rows(LINKS))


def kept_catalog(conn: Connection) -> None:
    for statement in (
        "CREATE TABLE indexes_ (name, index_name, unique_, field, place)",
        "INSERT INTO indexes_ VALUES ('orders', 'one', 1, 'a', 10), ('orders', 'one', 1, 'b', 9), "
        "('orders', 'by_shape', 0, 'shape', 1), ('ORDERS', 'one', 1, 'b', 1)",
        "CREATE TABLE links_ (name, link_name, field, other_schema, other_table, other_field, place)",
        "INSERT INTO links_ VALUES ('orders', 'to_parts', 'b', 'stock', 'parts', 'y', 2), "
        "('orders', 'to_parts', 'a', 'stock', 'parts', 'x', 1), ('orders', 'to_self', 'a', NULL, 'orders', 'b', 1)",
    ):
        conn.execute(text(statement))


def test_a_catalog_asked_in_sql_puts_its_rows_together() -> None:
    with create_engine("sqlite://").connect() as conn:
        kept_catalog(conn)
        whole = Kept(conn)
        assert whole.indexes() == {
            "orders": {
                "one": Indexed(True, ["b", "a"]),  # by their place, a number: 9 before 10
                "by_shape": Indexed(False, [None]),  # a column DCS does not read
            },
            "ORDERS": {"one": Indexed(True, [None])},
        }
        assert whole.links() == {
            "orders": {
                "to_parts": Link("stock", "parts", ["a", "b"], ["x", "y"]),
                "to_self": Link(None, "orders", ["a"], ["b"]),
            }
        }
        conn.execute(text("DELETE FROM indexes_"))
        assert len(whole.indexes()) == 2  # asked once


def test_one_tables_catalog_is_that_tables_whatever_the_server_finds() -> None:
    with create_engine("sqlite://").connect() as conn:
        kept_catalog(conn)
        assert list(Kept(conn, "orders").indexes()) == ["orders"]
        assert Kept(conn, "Orders").indexes() == {} == Kept(conn, "ORDERS").links()


class Several(Kept):
    """One of several namespaces: its queries name it, and it has a type whose values cannot be told apart."""

    ONE = " AND name = :name"

    def __init__(self, conn: Connection, space: str, name: str | None = None) -> None:
        super().__init__(conn, name, space=space)
        self.namespace = space

    def tables(self) -> Mapping[str, tuple[bool, int | None]]:
        return {
            str(r.name): (False, None)
            for r in self.rows("SELECT DISTINCT name FROM indexes_ WHERE :space = 'a'")
        }

    def tells_apart(self, field: Field) -> bool:
        return field.name != "b"


def test_a_source_of_several_namespaces_asks_each_once() -> None:
    with create_engine("sqlite://").connect() as conn:
        kept_catalog(conn)
        whole = Spaces(lambda space: Several(conn, space))
        assert whole.of("a") is whole.of("a")
        assert (whole.get_table_names("a"), whole.get_table_names("b")) == (["ORDERS", "orders"], [])
        assert whole.get_view_names("a") == []
        assert set(whole.get_multi_columns("a")) == {("a", "orders"), ("a", "ORDERS")}
        assert whole.get_multi_unique_constraints("a") == {}
        keys = {i["name"]: i["column_names"] for i in whole.get_multi_indexes("a")[("a", "orders")]}
        assert keys["one"] == [None, "a"]  # an index over what cannot tell rows apart is no key
        assert [link["referred_table"] for link in whole.get_multi_foreign_keys("a")[("a", "orders")]] == [
            "parts",
            "orders",
        ]
        with pytest.raises(NotImplementedError):
            whole.get_multi_pk_constraint("a")
        with pytest.raises(ValueError, match="namespace"):
            whole.of(None)


def test_a_package_says_every_part_itself() -> None:
    nothing = Dictionary()
    for part in (nothing.tables, nothing.fields, nothing.primary, nothing.indexes, nothing.links):
        with pytest.raises(NotImplementedError):
            part()
