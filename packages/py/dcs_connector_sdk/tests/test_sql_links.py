"""Which of a database's foreign keys tell a row's parent exactly (ADR-0193)."""

from __future__ import annotations

import pytest

from dcs_connector_sdk.sql.links import MAX_LINKS, foreign_keys, written_as
from dcs_connector_sdk.types import ColumnInfo, ForeignKeyInfo, StreamDescriptor


def table(
    name: str,
    columns: dict[str, str],
    *keys: ForeignKeyInfo,
    namespace: str | None = None,
    stream: str | None = None,
) -> StreamDescriptor:
    return StreamDescriptor(
        name=stream or name,
        title=name,
        primary_key=("id",),
        cursor_field=None,
        supports_incremental=False,
        namespace=namespace,
        table=name,
        kind="table",
        columns=tuple(ColumnInfo(c, t, True) for c, t in columns.items()),
        foreign_keys=keys,
    )


def refers(column: str, to: str, referred: str = "id", namespace: str | None = None) -> ForeignKeyInfo:
    return ForeignKeyInfo((column,), namespace, to, (referred,))


ORDERS = table("orders", {"id": "INTEGER", "no": "VARCHAR(20)"})


def test_a_foreign_key_between_chosen_tables_is_a_link() -> None:
    items = table("items", {"id": "BIGINT", "order_id": "BIGINT"}, refers("order_id", "orders"))
    keys = {"orders": ("id",), "items": ("id",)}
    link = {"columns": ["order_id"], "stream": "orders", "referred_columns": ["id"]}
    assert foreign_keys([ORDERS, items], keys) == {"items": [link]}
    # its parent is not among the tables the owner chose, or has nothing its rows are told apart by
    assert foreign_keys([ORDERS, items], {"items": ("id",)}) == {}
    assert foreign_keys([ORDERS, items], {"orders": (), "items": ("id",)}) == {}
    assert foreign_keys([ORDERS, items], {"orders": ("id",)}) == {}
    # the parent's records are made from another column than the key names
    assert foreign_keys([ORDERS, items], {"orders": ("no",), "items": ("id",)}) == {}
    assert foreign_keys([items], keys) == {}
    # a table that refers to itself, and the same key declared twice
    staff = table("staff", {"id": "int", "boss": "int"}, refers("boss", "staff"), refers("boss", "staff"))
    assert foreign_keys([staff], {"staff": ("id",)}) == {
        "staff": [{"columns": ["boss"], "stream": "staff", "referred_columns": ["id"]}]
    }


def test_a_key_of_several_columns_is_in_the_order_the_parent_is_told_apart_by() -> None:
    orders = table("orders", {"company": "varchar(4)", "no": "int"})
    lines = table(
        "lines",
        {"id": "int", "order_no": "int", "firm": "character varying(10)", "other": "int"},
        ForeignKeyInfo(("order_no", "firm"), None, "orders", ("no", "company")),
        ForeignKeyInfo(("order_no",), None, "orders", ("no",)),  # only a part of the key
        ForeignKeyInfo(("order_no", "order_no"), None, "orders", ("no", "company")),
    )
    assert foreign_keys([orders, lines], {"orders": ("company", "no"), "lines": ("id",)}) == {
        "lines": [
            {"columns": ["firm", "order_no"], "stream": "orders", "referred_columns": ["company", "no"]}
        ]
    }


def test_a_schema_that_is_not_named_is_the_tables_own() -> None:
    mine = table("orders", {"id": "int"}, namespace="old", stream="old_orders_1")
    public = table("orders", {"id": "int"}, namespace="public")
    lines = table(
        "lines",
        {"id": "int", "a": "int", "b": "int"},
        refers("a", "orders"),
        refers("b", "orders", namespace="public"),
        namespace="old",
        stream="old_lines_1",
    )
    keys = {"orders": ("id",), "old_orders_1": ("id",), "old_lines_1": ("id",)}
    found = foreign_keys([public, mine, lines], keys)["old_lines_1"]
    assert [(k["columns"], k["stream"]) for k in found] == [(["a"], "old_orders_1"), (["b"], "orders")]


def test_both_sides_must_write_a_value_alike() -> None:
    def linked(mine: str, theirs: str) -> bool:
        orders = table("orders", {"id": theirs})
        items = table("items", {"id": "int", "order_id": mine}, refers("order_id", "orders"))
        return bool(foreign_keys([orders, items], {"orders": ("id",), "items": ("id",)}))

    for mine, theirs in [
        ("INTEGER", "bigint"),
        ("int(10) unsigned", "BIGINT UNSIGNED"),
        ("NUMBER(10)", "NUMBER"),
        ("NUMBER(38,0)", "NUMBER(10, 0)"),
        ("numeric(12)", "bigint"),
        ("varchar(40)", "text"),
        ("VARCHAR2(40 CHAR)", "NVARCHAR2(40)"),
        ("numeric(10, 2)", "numeric(12,2)"),
        ("uuid", "UUID"),
        ("char(8)", "CHAR(8)"),
    ]:
        assert linked(mine, theirs), (mine, theirs)
    for mine, theirs in [
        ("numeric(10,2)", "int"),  # 5.00 and 5
        ("numeric", "int"),  # it may write 5.0
        ("NUMBER(10,2)", "NUMBER(10)"),
        ("varchar(10)", "int"),
        ("char(8)", "varchar(8)"),  # one is filled up with blanks
        ("char(8)", "char(10)"),
        ("timestamp(3)", "timestamp(6)"),
        ("uuid", "varchar(36)"),
    ]:
        assert not linked(mine, theirs), (mine, theirs)
    assert (
        foreign_keys(
            [ORDERS, table("items", {"id": "int"}, refers("gone", "orders"))],
            {"orders": ("id",), "items": ("id",)},
        )
        == {}
    )


@pytest.mark.parametrize("declared", ["", "(", "enum('a(b','c')", "timestamp(6) with time zone", "a b (c"])
def test_any_type_is_written_somehow(declared: str) -> None:
    assert written_as(declared) == written_as(declared.upper())


def test_a_table_names_no_more_links_than_a_manifest_takes() -> None:
    columns = {"id": "int"} | {f"c{n}": "int" for n in range(MAX_LINKS + 5)}
    many = table("many", columns, *(refers(f"c{n}", "orders") for n in range(MAX_LINKS + 5)))
    assert len(foreign_keys([ORDERS, many], {"orders": ("id",), "many": ("id",)})["many"]) == MAX_LINKS
