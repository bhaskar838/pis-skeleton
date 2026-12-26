"""An API's or a database's Ingestion Manifest v1: one entry per Bronze table, state on the stream's own (ADR-0116 §7,
ADR-0154)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_sdk.bronze import BronzeTable, BronzeWriter
from dcs_connector_sdk.manifest import StoredTable, api_manifest, database_manifest, timestamp
from dcs_connector_sdk.sql.nested import keyed
from dcs_connector_sdk.sql.testing import SPEC
from dcs_connector_sdk.state import StreamState
from dcs_contracts.manifest import ManifestError

BATCH = "0b6f4c8e-7d0a-4f43-9a51-2a3c3d0e9f10"
TENANT = "t_kesari0001"
SOURCE = "3a2b1c0d-9e8f-4a7b-b6c5-d4e3f2a1b0c9"
PRODUCER = {"service": "acquire-worker", "version": "0.4.0", "workflow_id": "wf:sync:abc"}
STARTED = datetime(2026, 12, 1, 5, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))


def _tables(tmp_path: Path) -> list[BronzeTable]:
    (work := tmp_path / "work").mkdir()
    (out := tmp_path / "out").mkdir()
    writer = BronzeWriter(work, parser="acme/1.0.0")
    writer.add("orders", [{"id": "1", "lines": [{"sku": "A"}]}], page=1)
    writer.add("plans", [{"id": "p"}], page=1)
    return writer.finish(out)


def _stored(tables: list[BronzeTable]) -> list[StoredTable]:
    landing = {
        "orders": "s3://dcs-dev/tenants/t/landing/orders/sync.jsonl.zst",
        "plans": "s3://dcs-dev/l/plans.jsonl.zst",
    }
    return [
        StoredTable(
            t,
            f"s3://dcs-dev/tenants/t/bronze/{t.dataset}/",
            (landing[t.stream],),
            "ab" * 32 if t.stream == "orders" else None,
        )
        for t in tables
    ]


def _manifest(acme_cls: Any, stored: list[StoredTable], **kw: Any) -> Any:
    args: dict[str, Any] = {
        "batch_id": BATCH,
        "tenant_id": TENANT,
        "source_id": SOURCE,
        "spec": acme_cls(None).spec(),
        "extracted_at": STARTED,
        "window": {"mode": "incremental", "from": "2026-01-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"},
        "tables": stored,
        "states": {"orders": StreamState("2026-03-02T09:00:00Z", frozenset({"a" * 32}))},
        "producer": PRODUCER,
        "consent_record_id": None,
    }
    return api_manifest(**{**args, **kw})


def test_an_api_batch_has_an_entry_per_table_and_state_on_the_streams_own(
    tmp_path: Path, acme_cls: Any
) -> None:
    doc = _manifest(acme_cls, _stored(_tables(tmp_path)))
    assert doc["channel"] == "API" and doc["connector"] == {"id": "acme", "version": "1.0.0"}
    assert doc["extracted_at"] == "2026-12-01T00:00:00Z"
    orders, lines, plans = doc["streams"]
    assert [s["stream"] for s in doc["streams"]] == ["orders", "orders-lines", "plans"]
    assert orders["primary_key"] == ["id"] and orders["cursor_field"] == "updated_at"
    assert orders["state_after"] == {"v": 1, "cursor": "2026-03-02T09:00:00Z", "boundary": ["a" * 32]}
    assert orders["checksums"]["landing"] == "sha256:" + "ab" * 32
    assert orders["source_locator"] == {"stream": "orders", "path": "$[*]"}
    assert lines["source_locator"] == {"stream": "orders", "path": "$[*].lines[*]", "parent": "orders"}
    assert "primary_key" not in lines and "state_after" not in lines
    assert lines["landing_uris"] == orders["landing_uris"]
    assert (
        plans["cursor_field"] is None and "state_after" not in plans and "landing" not in plans["checksums"]
    )


def test_a_manifest_that_does_not_fit_the_contract_is_refused(tmp_path: Path, acme_cls: Any) -> None:
    stored = _stored(_tables(tmp_path))
    with pytest.raises(ManifestError):
        _manifest(acme_cls, stored, batch_id="not-a-uuid")
    with pytest.raises(ManifestError):
        _manifest(acme_cls, [])  # a batch holds at least one table


def test_a_table_of_another_connectors_stream_is_refused(tmp_path: Path, acme_cls: Any) -> None:
    (work := tmp_path / "w").mkdir()
    (out := tmp_path / "o").mkdir()
    writer = BronzeWriter(work, parser="acme/1.0.0")
    writer.add("refunds", [{"id": "r"}], page=1)
    with pytest.raises(ValueError, match="does not have"):
        _manifest(acme_cls, _stored_any(writer.finish(out)))


def _database(stored: list[StoredTable], states: dict[str, StreamState], links: Any = None) -> Any:
    return database_manifest(
        batch_id=BATCH,
        tenant_id=TENANT,
        source_id=SOURCE,
        spec=SPEC,  # type: ignore[arg-type]
        extracted_at=STARTED,
        window={"mode": "full", "to": "2026-12-01T00:00:00Z"},
        tables=stored,
        states=states,
        producer=PRODUCER,  # type: ignore[arg-type]
        consent_record_id=None,
        links=links,
    )


def test_a_database_batchs_tables_take_their_key_and_cursor_from_their_states(tmp_path: Path) -> None:
    (work := tmp_path / "w").mkdir()
    (out := tmp_path / "o").mkdir()
    writer = BronzeWriter(work, parser="lite/1.0.0")
    line = {"_key": "1/lines/1", "_parent_key": "1", "sku": "a"}
    writer.add("orders", [{"id": 1, "updated_at": "2026-03-02T09:00:00", "lines": [line]}], page=1)
    writer.add("audit_log", [{"what": "w", "tags": ["a"]}], page=1)
    stored = _stored_any(writer.finish(out))
    states = {
        "orders": StreamState("2026-03-02T09:00:00", key=("id",), cursor_field="updated_at"),
        "audit_log": StreamState(whole_at="2026-12-01T00:00:00+00:00"),
    }
    doc = _database(stored, states)
    assert doc["channel"] == "DATABASE" and doc["connector"] == {"id": "lite", "version": "1.0.0"}
    by_name = {s["stream"]: s for s in doc["streams"]}
    assert by_name["orders"]["primary_key"] == ["id"] and by_name["orders"]["cursor_field"] == "updated_at"
    assert by_name["audit_log"]["primary_key"] == [] and by_name["audit_log"]["cursor_field"] is None
    assert by_name["orders"]["state_after"] == states["orders"].to_json()
    lines = by_name["orders-lines"]  # a document's lines carry a key of their own, and no state
    assert lines["primary_key"] == ["_key"] and "state_after" not in lines
    assert "primary_key" not in by_name["audit_log-tags"]
    with pytest.raises(ValueError, match="does not have"):  # a table that was read always has a state
        _database(stored, {"orders": states["orders"]})


def test_a_database_batch_says_whose_rows_a_tables_rows_belong_to(tmp_path: Path) -> None:
    """ADR-0193: the tables' foreign keys, and whose list an item of a document is in."""
    (work := tmp_path / "w").mkdir()
    (out := tmp_path / "o").mkdir()
    writer = BronzeWriter(work, parser="lite/1.0.0")
    order = {"id": 1, "lines": [{"sku": "a", "taxes": [{"rate": 9}]}]}
    writer.add("orders", [keyed(order, ("id",))], page=1)
    writer.add("visits", [keyed({"day": "2026-12-01", "no": 1, "tags": ["a"]}, ("day", "no"))], page=1)
    writer.add("payments", [{"id": 7, "order_id": 1}], page=1)
    stored = _stored_any(writer.finish(out))
    states = {
        "orders": StreamState(key=("id",)),
        "visits": StreamState(key=("day", "no")),
        "payments": StreamState(key=("id",)),
    }
    paid = {"columns": ["order_id"], "stream": "orders", "referred_columns": ["id"]}
    doc = _database(stored, states, {"payments": [paid]})
    assert doc["manifest_version"] == "2.0"
    assert {s["stream"]: s.get("foreign_keys") for s in doc["streams"]} == {
        "orders": None,
        "orders-lines": [{"columns": ["_parent_key"], "stream": "orders", "referred_columns": ["id"]}],
        "orders-lines-taxes": [
            {"columns": ["_parent_key"], "stream": "orders-lines", "referred_columns": ["_key"]}
        ],
        "visits": None,
        "visits-tags": None,  # its owner's key is two columns, in one text
        "payments": [paid],
    }
    # an older reader is not asked to read what a batch does not say
    alone = [t for t in stored if t.table.stream == "payments"]
    assert _database(alone, {"payments": states["payments"]})["manifest_version"] == "1.0"


def test_two_tables_of_one_dataset_name_are_refused(tmp_path: Path, acme_cls: Any) -> None:
    stored = _stored(_tables(tmp_path))
    with pytest.raises(ValueError, match="one dataset name"):
        _manifest(acme_cls, [*stored, stored[0]])  # the registry would keep only one of them


def _stored_any(tables: list[BronzeTable]) -> list[StoredTable]:
    return [StoredTable(t, f"s3://dcs-dev/b/{t.dataset}/", ("s3://dcs-dev/l/x.jsonl.zst",)) for t in tables]


def test_timestamps_are_utc() -> None:
    assert timestamp(datetime(2026, 1, 1, tzinfo=UTC)) == "2026-01-01T00:00:00Z"
