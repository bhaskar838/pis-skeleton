"""Cursor state: kept by DCS, read from the cursor inclusive, records at the boundary not read twice (ADR-0116)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from dcs_connector_sdk import state as state_module
from dcs_connector_sdk.state import CursorTracker, StateError, StreamState, order, record_key, value_at

# -- StreamState ------------------------------------------------------------------------------------------------------


def test_a_state_round_trips_through_json() -> None:
    kept = StreamState("2026-03-02T09:00:00Z", frozenset({"a" * 32, "b" * 32}))
    doc = kept.to_json()
    assert doc == {"v": 1, "cursor": "2026-03-02T09:00:00Z", "boundary": ["a" * 32, "b" * 32]}
    assert StreamState.from_json(doc) == kept
    assert StreamState.from_json(StreamState().to_json()) == StreamState()


@pytest.mark.parametrize(
    ("doc", "says"),
    [
        (None, "unknown state version"),
        ({"v": 3, "cursor": None, "boundary": []}, "unknown state version"),
        ({"v": 1, "cursor": True, "boundary": []}, "cursor"),
        ({"v": 1, "cursor": {"at": 1}, "boundary": []}, "cursor"),
        ({"v": 1, "cursor": 1, "boundary": "x"}, "boundary: a list"),
        ({"v": 1, "cursor": 1, "boundary": ["short"]}, "hashed keys"),
        ({"v": 1, "cursor": 1, "boundary": [7]}, "hashed keys"),
        ({"v": 1, "cursor": None, "boundary": ["a" * 32]}, "without a cursor"),
    ],
)
def test_a_state_that_cannot_be_read_is_refused(doc: Any, says: str) -> None:
    with pytest.raises(StateError, match=says):
        StreamState.from_json(doc)


def test_a_boundary_past_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_module, "MAX_BOUNDARY", 1)
    with pytest.raises(StateError, match="boundary: a list"):
        StreamState.from_json({"v": 1, "cursor": 1, "boundary": ["a" * 32, "b" * 32]})


# -- a database table's state (version 2, ADR-0152 §6) ----------------------------------------------------------------


@pytest.mark.parametrize(
    "kept",
    [
        StreamState(
            mode="snapshot",
            position=(42, "eu"),
            high_water="2026-03-02T09:00:00",
            whole_at="2026-03-02T10:00:00+00:00",
        ),
        StreamState(mode="snapshot", whole_at="2026-03-02T10:00:00+00:00"),
        StreamState(
            7, frozenset({"a" * 32}), mode="increment", position=(7, 3), whole_at="2026-03-02T10:00:00+00:00"
        ),
        StreamState("2026-03-02T09:00:00", whole_at="2026-03-02T10:00:00+00:00"),
        StreamState(whole_at="2026-03-02T10:00:00+00:00"),
        StreamState(high_water=12),
        StreamState(mode="snapshot", position=(None, True, "x")),
        StreamState(
            5, whole_at="2026-03-02T10:00:00+00:00", key=("Order ID", "line"), cursor_field="updated_at"
        ),
        StreamState(key=("id",)),
        StreamState(cursor_field="updated_at"),
    ],
)
def test_a_table_state_round_trips_as_version_2(kept: StreamState) -> None:
    doc = kept.to_json()
    assert doc["v"] == 2
    assert set(doc) == {
        *("v", "cursor", "boundary", "mode", "position", "high_water", "whole_at", "key", "cursor_field")
    }
    assert StreamState.from_json(doc) == kept
    assert kept.is_table


def test_an_api_state_is_still_written_as_version_1() -> None:
    assert not StreamState(5).is_table
    assert StreamState(5).to_json() == {"v": 1, "cursor": 5, "boundary": []}


def _table(**changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "v": 2,
        "cursor": None,
        "boundary": [],
        "mode": "snapshot",
        "position": [1],
        "high_water": None,
        "whole_at": None,
        "key": ["id"],
        "cursor_field": None,
    }
    return doc | changes


@pytest.mark.parametrize(
    ("doc", "says"),
    [
        (_table(mode="whole"), "mode"),
        (_table(position="1"), "position: a list"),
        (_table(position=[]), "position: a list"),
        (_table(position=list(range(state_module.MAX_POSITION + 1))), "position: a list"),
        (_table(position=[1.5]), "position: a list"),
        (_table(position=[{"a": 1}]), "position: a list"),
        (_table(mode=None), "position: only with a mode"),
        (_table(mode="increment", position=None), "position: only with a mode"),
        (_table(high_water=True), "high_water"),
        (_table(high_water=1.5), "high_water"),
        (_table(whole_at=5), "whole_at"),
        (_table(whole_at="yesterday"), "whole_at"),
        (_table(cursor=None, boundary=["a" * 32]), "without a cursor"),
        (_table(key="id"), "key: a list"),
        (_table(key=[""]), "key: a list"),
        (_table(key=[1]), "key: a list"),
        (_table(key=[f"k{n}" for n in range(state_module.MAX_KEY + 1)]), "key: a list"),
        (_table(cursor_field=""), "cursor_field"),
        (_table(cursor_field="x" * 301), "cursor_field"),
    ],
)
def test_a_table_state_that_cannot_be_read_is_refused(doc: Any, says: str) -> None:
    with pytest.raises(StateError, match=says):
        StreamState.from_json(doc)


# -- values and keys --------------------------------------------------------------------------------------------------


def test_value_at_follows_dotted_paths() -> None:
    record = {"updatedAt": 5, "properties": {"hs_lastmodifieddate": "2026-01-01"}}
    assert value_at(record, "updatedAt") == 5
    assert value_at(record, "properties.hs_lastmodifieddate") == "2026-01-01"
    assert value_at(record, "properties.missing") is None
    assert value_at(record, "updatedAt.deeper") is None


def test_a_record_key_is_a_hash_of_its_key_values() -> None:
    key = record_key({"id": "ord_3", "other": 1}, ["id"])
    assert key == record_key({"id": "ord_3", "other": 2}, ["id"])
    assert key != record_key({"id": "ord_4"}, ["id"])
    assert len(key) == 32 and "ord_3" not in key
    assert record_key({"a": 1, "b": 2}, ["a", "b"]) != record_key({"a": 2, "b": 1}, ["a", "b"])


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        ("integer", 7, 7),
        ("integer", "12", 12),
        ("integer", 3.0, 3),
        ("number", "1200.50", Decimal("1200.50")),
        ("number", 2.5, Decimal("2.5")),
        ("datetime", "2026-03-02T09:00:00Z", datetime(2026, 3, 2, 9, tzinfo=UTC)),
        ("datetime", "2026-03-02T14:30:00+05:30", datetime(2026, 3, 2, 9, tzinfo=UTC)),
        ("datetime", "2026-03-02T09:00:00", datetime(2026, 3, 2, 9, tzinfo=UTC)),  # no offset: UTC
        ("datetime", 1772442000, datetime(2026, 3, 2, 9, tzinfo=UTC)),
        ("datetime", "1772442000", datetime(2026, 3, 2, 9, tzinfo=UTC)),
        ("datetime", " 1772442000.5 ", datetime(2026, 3, 2, 9, 0, 0, 500000, tzinfo=UTC)),
        ("string", "cur_00042", "cur_00042"),
    ],
)
def test_cursor_values_compare_by_their_kind(kind: Any, value: Any, expected: Any) -> None:
    assert order(kind, value) == expected


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("integer", None),
        ("integer", True),
        ("integer", 2.5),
        ("number", "many"),
        ("number", "NaN"),  # a database's: it compares with nothing
        ("number", Decimal("NaN")),
        ("datetime", "yesterday"),
        ("datetime", False),
        ("datetime", ["2026"]),
        ("string", 42),
    ],
)
def test_a_cursor_value_that_cannot_be_read_says_so(kind: Any, value: Any) -> None:
    with pytest.raises(ValueError):
        order(kind, value)


# -- CursorTracker ----------------------------------------------------------------------------------------------------


def _tracker(start: StreamState | None = None, kind: Any = "datetime") -> CursorTracker:
    return CursorTracker(kind, "updated_at", ["id"], start or StreamState())


def test_a_first_read_admits_everything_and_keeps_the_highest_cursor_in_any_order() -> None:
    tracker = _tracker()
    records = [
        {"id": "1", "updated_at": "2026-02-01T08:00:00Z"},
        {"id": "2", "updated_at": "2026-03-02T09:00:00Z"},
        {"id": "3", "updated_at": "2026-03-02T09:00:00+00:00"},
        {"id": "4", "updated_at": "2026-01-20T00:00:00Z"},
    ]
    assert all(tracker.admit(r) for r in records)
    kept = tracker.state()
    assert kept.cursor == "2026-03-02T09:00:00Z"  # as received: the first record at the highest value
    assert kept.boundary == {record_key(records[1], ["id"]), record_key(records[2], ["id"])}


def test_a_read_from_a_cursor_drops_what_was_committed_before() -> None:
    at = {"id": "2", "updated_at": "2026-03-02T09:00:00Z"}
    start = StreamState("2026-03-02T09:00:00Z", frozenset({record_key(at, ["id"])}))
    tracker = _tracker(start)
    assert not tracker.admit(at)  # at the cursor and read before
    assert not tracker.admit({"id": "0", "updated_at": "2026-01-01T00:00:00Z"})  # before the cursor
    assert tracker.admit({"id": "6", "updated_at": "2026-03-02T09:00:00Z"})  # at the cursor, new
    assert (tracker.repeated, tracker.before_cursor, tracker.unreadable) == (1, 1, 0)
    kept = tracker.state()
    assert kept.cursor == "2026-03-02T09:00:00Z"
    assert kept.boundary == start.boundary | {record_key({"id": "6"}, ["id"])}  # the old boundary is kept too


def test_a_read_past_the_cursor_starts_a_new_boundary() -> None:
    start = StreamState("2026-03-02T09:00:00Z", frozenset({"a" * 32}))
    tracker = _tracker(start)
    assert tracker.admit({"id": "6", "updated_at": "2026-03-02T09:00:00Z"})
    assert tracker.admit({"id": "3", "updated_at": "2026-03-05T10:00:00Z"})
    assert tracker.state() == StreamState(
        "2026-03-05T10:00:00Z", frozenset({record_key({"id": "3"}, ["id"])})
    )


def test_a_read_with_nothing_new_keeps_the_state() -> None:
    start = StreamState(100, frozenset({"a" * 32}))
    tracker = _tracker(start, kind="integer")
    assert not tracker.admit({"id": "1", "updated_at": 99})
    assert tracker.state() is start


def test_a_record_whose_cursor_cannot_be_read_is_kept_but_moves_nothing() -> None:
    tracker = _tracker()
    assert tracker.admit({"id": "1", "updated_at": "soon"})
    assert tracker.admit({"id": "2"})
    assert tracker.admit({"id": "3", "updated_at": 10**20})  # past what a date-time holds
    assert tracker.unreadable == 3
    assert tracker.state() == StreamState()


def test_a_boundary_too_wide_is_cut_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_module, "MAX_BOUNDARY", 2)
    tracker = _tracker(kind="integer")
    for i in range(4):
        tracker.admit({"id": str(i), "updated_at": 5})
    assert tracker.boundary_full
    assert len(tracker.state().boundary) == 2


def test_a_boundary_too_wide_with_the_old_one_is_cut_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_module, "MAX_BOUNDARY", 2)
    start = StreamState(5, frozenset({"a" * 32, "b" * 32}))
    tracker = _tracker(start, kind="integer")
    assert tracker.admit({"id": "9", "updated_at": 5})
    assert not tracker.boundary_full
    kept = tracker.state()
    assert tracker.boundary_full and len(kept.boundary) == 2 and kept.cursor == 5


def test_decimal_cursors_compare_and_are_kept_as_their_text() -> None:
    from decimal import Decimal

    assert order("datetime", Decimal("1772442000.5")) == datetime(2026, 3, 2, 9, 0, 0, 500000, tzinfo=UTC)
    assert order("integer", Decimal("7")) == 7
    with pytest.raises(ValueError):
        order("integer", Decimal("7.5"))
    tracker = _tracker(kind="number")
    assert tracker.admit({"id": "1", "updated_at": Decimal("10.50")})
    kept = tracker.state()
    assert kept.cursor == "10.50" and StreamState.from_json(kept.to_json()) == kept
    assert order("number", kept.cursor) == Decimal("10.50")


def test_a_microsoft_json_date_is_an_instant() -> None:
    """Xero's last change (ADR-0133): milliseconds since 1970, the offset only where it was shown."""
    assert order("datetime", "/Date(1573755038314+0000)/") == datetime(
        2019, 11, 14, 18, 10, 38, 314000, tzinfo=UTC
    )
    assert order("datetime", "/Date(1573755038314)/") == order("datetime", "/Date(1573755038314+1300)/")
