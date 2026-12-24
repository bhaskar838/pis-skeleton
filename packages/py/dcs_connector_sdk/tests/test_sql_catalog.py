"""A discovery kept as bytes and read back (ADR-0154)."""

from __future__ import annotations

import json
import zlib
from pathlib import Path

import pytest

from dcs_connector_sdk.sql import catalog
from dcs_connector_sdk.sql.catalog import CatalogError, from_bytes, to_bytes
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.sql.testing import Lite, build, nearby
from dcs_connector_sdk.types import ResolvedConfig


@pytest.fixture
def found(tmp_path: Path) -> Discovery:
    build(tmp_path / "shop.db")
    cfg = ResolvedConfig({"path": str(tmp_path / "shop.db")}, "api_key", {"key": "k" * 12})
    return Lite(nearby).tables(cfg)


def test_a_discovery_is_read_back_as_it_was_found(found: Discovery) -> None:
    data, held = to_bytes(found)
    assert held == found and from_bytes(data) == found
    orders = next(t for t in found.tables if t.name == "orders")
    assert {c.name: c.cursor for c in orders.columns} == {
        "id": "integer",
        "amount": "integer",
        "note": None,
        "updated_at": "datetime",
    }
    lines = next(t for t in found.tables if t.table == "order_lines")
    assert lines.foreign_keys or lines.primary_key  # its shape came through whole
    assert from_bytes(to_bytes(Discovery((), 3))[0]) == Discovery((), 3)


@pytest.mark.parametrize(
    "data",
    [
        b"not compressed",
        zlib.compress(b"not json"),
        zlib.compress(b"[]"),
        zlib.compress(json.dumps({"v": 2, "left_out": 0, "tables": []}).encode()),
        zlib.compress(json.dumps({"v": 1, "left_out": 0, "tables": [{"stream": "x"}]}).encode()),
        zlib.compress(json.dumps({"v": 1, "left_out": 0, "tables": []}).encode())[:-3],
    ],
)
def test_other_bytes_are_refused(data: bytes) -> None:
    with pytest.raises(CatalogError):
        from_bytes(data)


def test_a_document_past_the_cap_is_not_expanded(found: Discovery, monkeypatch: pytest.MonkeyPatch) -> None:
    data, _ = to_bytes(found)
    monkeypatch.setattr(catalog, "MAX_BYTES", 64)
    with pytest.raises(CatalogError, match="too large"):
        from_bytes(data)


def test_tables_past_the_cap_are_left_out_and_counted(
    found: Discovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog, "MAX_BYTES", 1_000)
    data, held = to_bytes(Discovery(found.tables, 2))
    assert 0 < len(held.tables) < len(found.tables)
    assert held.tables == found.tables[: len(held.tables)]
    assert held.left_out == 2 + len(found.tables) - len(held.tables)
    assert from_bytes(data) == held
