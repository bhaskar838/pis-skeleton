"""Discovery's pieces: a column's Python type, how a cursor in it compares, its declared type, cursor candidates and
a table's key (ADR-0152 §5). Discovery over a real database is in ``test_sql_connector``."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import Date, DateTime, Float, Integer, LargeBinary, Numeric, String
from sqlalchemy.types import NullType, TypeEngine

from dcs_connector_sdk.sql.discovery import _declared, _key, candidates, cursor_kind, identifies, python_type
from dcs_connector_sdk.types import ColumnInfo


class Unprintable(TypeEngine[Any]):
    def __str__(self) -> str:
        raise RuntimeError("cannot print")


class Unknown(TypeEngine[Any]):
    @property
    def python_type(self) -> type[Any]:
        raise NotImplementedError


@pytest.mark.parametrize(
    ("column_type", "kind"),
    [
        (DateTime(), "datetime"),
        (Date(), "datetime"),
        (Integer(), "integer"),
        (Numeric(12, 2), "number"),
        (Float(), "number"),
        (LargeBinary(), "string"),  # SQL Server's rowversion
        (String(), None),
        (NullType(), None),
    ],
)
def test_how_a_cursor_compares_comes_from_the_columns_type(column_type: Any, kind: str | None) -> None:
    assert cursor_kind(column_type) == kind


def test_a_type_without_a_python_type_has_none() -> None:
    assert python_type(Unprintable()) is None  # SQLAlchemy says ``object``
    assert python_type(Unknown()) is None
    assert python_type(Integer()) is int


def test_a_type_that_cannot_print_itself_is_named_by_its_class() -> None:
    assert _declared(Numeric(12, 2)) == "NUMERIC(12, 2)"
    assert _declared(Unprintable()) == "Unprintable"


def column(name: str, column_type: Any, nullable: bool = True) -> Any:
    return {"name": name, "type": column_type, "nullable": nullable}


def test_candidates_rank_the_engines_columns_then_not_null_then_indexed() -> None:
    reflected = [
        column("id", Integer(), False),
        column("modified", DateTime()),
        column("Updated At", DateTime()),
        column("last_update", DateTime(), False),
        column("updated_by", String()),
        column("updated", String()),  # named like one, but text
        column("row_ver", LargeBinary(), False),
    ]
    columns = [ColumnInfo(c["name"], "", c["nullable"], cursor_kind(c["type"])) for c in reflected]
    assert candidates(columns, frozenset({"row_ver"}), frozenset({"modified"})) == (
        "row_ver",
        "last_update",
        "modified",
        "Updated At",
    )


@pytest.mark.parametrize(
    ("columns", "options", "tells"),
    [
        (["email"], {}, True),
        (["email"], {"postgresql_where": None, "postgresql_include": []}, True),
        (["email"], {"postgresql_where": "active"}, False),  # unique among some rows
        (["email"], {"sqlite_where": "active"}, False),
        (["email"], {"postgresql_invalid": True}, False),  # its build stopped at a repeated value
        (["email", None], {}, False),  # over (email, lower(note)): two rows may share the email
        ([], {}, False),
    ],
)
def test_only_an_index_over_every_row_and_plain_columns_tells_rows_apart(
    columns: list[str | None], options: dict[str, Any], tells: bool
) -> None:
    assert identifies(columns, options) is tells


def test_a_tables_key_is_its_primary_key_else_its_smallest_not_null_unique() -> None:
    columns = {
        c["name"]: c
        for c in [column("a", Integer(), False), column("b", Integer(), False), column("c", Integer())]
    }
    assert _key(["c"], [["a"]], columns) == ("c",)
    assert _key([], [["a", "b"], ["b"], ["c"]], columns) == ("b",)
    assert _key([], [["c"], [], ["x"]], columns) == ()
