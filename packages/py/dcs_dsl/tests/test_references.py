"""What a field that refers to another record is written as (ADR-0193)."""

from __future__ import annotations

import pytest

from dcs_dsl import DslError, Reference, key_shape, over, parse, ref_of, reference, unparse

KEY = parse('trim(col("order_id"))')


def test_a_reference_names_the_same_rows_record_or_another_streams() -> None:
    assert reference(parse("ref(order)")) == Reference("order")
    found = reference(parse('ref_of(order, "public-orders_2", trim(col("order_id")))'))
    assert found is not None and (found.entity, found.stream) == ("order", "public-orders_2")
    assert found.key is not None and unparse(found.key) == unparse(KEY)
    assert unparse(ref_of("order", "orders", KEY)) == 'ref_of(order, "orders", trim(col("order_id")))'


@pytest.mark.parametrize("text", ['col("order_id")', '"ref"', "null", 'ref("order")', "ref(a, b)", "ref()"])
def test_anything_else_is_none(text: str) -> None:
    assert reference(parse(text)) is None


@pytest.mark.parametrize(
    "text",
    [
        "ref_of(order)",
        'ref_of(order, "orders")',
        'ref_of("order", "orders", col("order_id"))',
        'ref_of(order, orders, col("order_id"))',
        'ref_of(order, "Orders", col("order_id"))',
        'ref_of(order, "a__b", col("order_id"))',
        'ref_of(order, "", col("order_id"))',
        f'ref_of(order, "{"a" * 129}", col("order_id"))',
        'ref_of(order, "orders", col("order_id"), 1)',
    ],
)
def test_one_that_is_not_written_as_one_says_how(text: str) -> None:
    with pytest.raises(DslError, match="write ref_of"):
        reference(parse(text))


def test_a_keys_shape_is_how_it_is_made_not_what_its_columns_are_called() -> None:
    assert key_shape(parse('trim(col("id"))')) == key_shape(KEY)
    two = parse('hash_id(col("order_id"), col("line_no"))')
    assert key_shape(two) == key_shape(parse('hash_id(col("o"), col("l"))'))
    # another way to write it, another order of the same column, a column read twice: other keys
    assert key_shape(two) != key_shape(parse('hash_id(col("o"), col("o"))'))
    assert key_shape(parse('col("id")')) != key_shape(KEY)
    mapped = parse('map_values(col("k"), {"a": "b"})')
    assert key_shape(mapped) == 'map_values(col("0"), {"a": "b"})'


def test_a_key_is_read_from_the_columns_that_stand_for_its_own() -> None:
    key = parse('hash_id(col("id"), col("company"))')
    columns = {"id": "order_id", "company": "order_company", "more": "x"}
    found = over(key, columns)
    assert found is not None and unparse(found) == 'hash_id(col("order_id"), col("order_company"))'
    assert over(key, {"id": "order_id"}) is None
