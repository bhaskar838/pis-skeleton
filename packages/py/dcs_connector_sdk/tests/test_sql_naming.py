"""A table's stream name: stable, safe in object keys, never shared by two tables (ADR-0152 §4)."""

from __future__ import annotations

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from dcs_connector_sdk.sql.naming import MAX_STREAM, clashing, stream_name

# sync_state's check and Connector Spec's stream pattern
STREAM = re.compile(r"^[a-z0-9]+([_-][a-z0-9]+)*$")


@pytest.mark.parametrize(
    ("namespace", "table", "name"),
    [
        ("public", "orders", "orders"),
        (None, "orders", "orders"),
        ("public", "Orders", "orders_eff3f5f2"),
        (None, "Orders", "orders_b7e8acdd"),
        ("sales", "order_lines", "sales_order_lines_d10856ad"),
        ("sales_order", "lines", "sales_order_lines_34492263"),
        ("sales", "order lines", "sales_order_lines_943b2ffb"),
    ],
)
def test_names_are_the_ones_the_adr_shows(namespace: str | None, table: str, name: str) -> None:
    """Pinned: a stream's name names its dataset, from which core IDs are made, so it never changes."""
    assert stream_name(namespace, table, ["public"]) == name


def test_tables_whose_safe_names_meet_still_get_their_own() -> None:
    names = {stream_name(ns, t, ["public"]) for ns, t in [("sales", "order_lines"), ("sales_order", "lines")]}
    assert len(names) == 2


def test_a_name_with_nothing_safe_in_it_still_gets_one() -> None:
    assert re.fullmatch(r"t_[0-9a-f]{8}", stream_name("public", "表", ["public"]))
    assert re.fullmatch(r"t_[0-9a-f]{8}", stream_name("---", "!!!"))


def test_a_long_name_is_cut_to_the_limit() -> None:
    name = stream_name("warehouse", "a_very_long_table_name_" * 5)
    assert len(name) <= MAX_STREAM
    assert STREAM.fullmatch(name)
    bare = "x" * (MAX_STREAM + 1)
    assert stream_name(None, bare) != bare
    assert len(stream_name(None, bare)) <= MAX_STREAM


@given(st.one_of(st.none(), st.text(min_size=1, max_size=80)), st.text(min_size=1, max_size=200))
def test_every_name_is_a_valid_stream_name(namespace: str | None, table: str) -> None:
    name = stream_name(namespace, table, ["public", "dbo"])
    assert len(name) <= MAX_STREAM
    assert STREAM.fullmatch(name)


def test_clashing_names_are_found() -> None:
    assert clashing(["a", "b", "a", "c", "c", "c"]) == {"a", "c"}
    assert clashing(["a", "b"]) == set()
