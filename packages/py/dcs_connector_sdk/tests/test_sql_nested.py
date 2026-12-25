"""The keys of a document's list items (ADR-0172 §4): the same in every read, short, and never lost to a name."""

from __future__ import annotations

from typing import Any

import pytest

from dcs_connector_sdk.sql.nested import LONGEST, keyed


def test_every_item_says_which_it_is_and_whose() -> None:
    order = {
        "_id": "o1",
        "customer": {"name": "Asha", "tags": ["new", None]},
        "lines": [{"sku": "a", "taxes": [{"rate": 9}, {"rate": 9}]}, {"sku": "a", "taxes": []}],
        "grid": [[1, {"x": 2}]],
        "none": [],
    }
    assert keyed(order, ("_id",)) == {
        "_id": "o1",
        "customer": {
            "name": "Asha",
            "tags": [
                {"_key": "o1/customer.tags/1", "_parent_key": "o1", "value": "new"},
                {"_key": "o1/customer.tags/2", "_parent_key": "o1", "value": None},
            ],
        },
        "lines": [
            {
                "_key": "o1/lines/1",
                "_parent_key": "o1",
                "sku": "a",
                "taxes": [
                    {"_key": "o1/lines/1/taxes/1", "_parent_key": "o1/lines/1", "rate": 9},
                    {"_key": "o1/lines/1/taxes/2", "_parent_key": "o1/lines/1", "rate": 9},
                ],
            },
            {"_key": "o1/lines/2", "_parent_key": "o1", "sku": "a", "taxes": []},
        ],
        "grid": [{"_key": "o1/grid/1", "_parent_key": "o1", "1": 1, "2": {"x": 2}}],
        "none": [],
    }


@pytest.mark.parametrize(
    ("items", "ends"),
    [
        ([{"_id": "a"}, {"_id": "b"}], ["a", "b"]),  # taking the first out leaves the second its key
        ([{"_id": 7}, {"_id": 8}], ["7", "8"]),
        ([{"_id": "a"}, {"_id": "a"}], ["1", "2"]),  # copied with its ID
        ([{"_id": 1}, {"_id": "1"}], ["1", "2"]),
        ([{"_id": "a"}, {"sku": "b"}], ["1", "2"]),
        ([{"_id": "a"}, "b"], ["1", "2"]),
        ([{"_id": None}, {"_id": "b"}], ["1", "2"]),
        ([{"_id": True}, {"_id": "b"}], ["1", "2"]),
        ([{"_id": ""}, {"_id": "b"}], ["1", "2"]),
        ([{"_id": "a" * 65}, {"_id": "b"}], ["1", "2"]),
    ],
)
def test_an_items_own_id_stands_for_its_place(items: list[Any], ends: list[str]) -> None:
    found = keyed({"_id": "o", "l": items}, ("_id",))["l"]
    assert [i["_key"] for i in found] == [f"o/l/{end}" for end in ends]


@pytest.mark.parametrize(
    ("record", "key", "owner"),
    [
        ({"_id": 12}, ("_id",), "12"),
        ({"_id": None}, ("_id",), "null"),
        ({"shop": "a", "no": 1}, ("shop", "no"), '["a", 1]'),
    ],
)
def test_the_owner_is_the_records_own_key(record: dict[str, Any], key: tuple[str, ...], owner: str) -> None:
    (item,) = keyed({**record, "l": [1]}, key)["l"]
    assert item == {"_key": f"{owner}/l/1", "_parent_key": owner, "value": 1}


def test_a_field_with_a_keys_name_is_kept_beside_it() -> None:
    (item,) = keyed({"_id": "o", "l": [{"_key": "mine", "_parent_key": "whose"}]}, ("_id",))["l"]
    assert item == {"_key": "o/l/1", "_parent_key": "o", "_key_2": "mine", "_parent_key_2": "whose"}


def test_a_key_is_never_long() -> None:
    deep: Any = {"v": 1}
    for _ in range(30):
        deep = {"a" * 100: [deep]}
    at: Any = keyed({"_id": "x" * 1_000_000, "l": [deep]}, ("_id",))
    seen: set[str] = set()
    items = at["l"]
    while items:
        (item,) = items
        assert len(item["_key"]) <= LONGEST + 66 and item["_key"] not in seen
        seen.add(item["_key"])
        items = item.get("a" * 100)
    assert len(seen) == 31
    other: Any = keyed({"_id": "x" * 999_999 + "y", "l": [1]}, ("_id",))
    assert other["l"][0]["_key"] not in seen
