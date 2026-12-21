"""Checkpoints (ADR-0126): a stream stored is written down so a retried attempt resumes from it; a checkpoint is
believed only for this run's earlier attempts, this sync, stream and batch, and only where it names that batch's own
objects."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from acquire_worker.checkpoints import Checkpoint, CheckpointError, from_json, resumable, to_json
from acquire_worker.contracts import StreamOutcome
from acquire_worker.storage import bronze_prefix, checkpoint_key, landing_key
from dcs_connector_sdk.bronze import BronzePart, BronzeTable
from dcs_connector_sdk.manifest import StoredTable
from dcs_connector_sdk.state import StreamState

BUCKET, TENANT, SOURCE, BATCH, RUN = "dcs-test", "t_ab12cd34", "src-1", "batch-1", "run-1"


def stored(dataset: str, stream: str = "orders") -> StoredTable:
    table = BronzeTable(
        dataset=dataset,
        name=dataset,
        stream=stream,
        locator={"stream": stream},
        columns=["id", "amount"],
        original_columns=["id", None],
        row_count=3,
        parts=[BronzePart("part-00000.parquet", 3, 2048, "ab" * 32)],
        schema_hash="cd" * 32,
        checksum="ef" * 32,
        parser="shop/1.0.0",
        warnings=["a_warning"],
    )
    return StoredTable(
        table,
        f"s3://{BUCKET}/{bronze_prefix(TENANT, SOURCE, dataset, BATCH)}",
        (f"s3://{BUCKET}/{landing_key(TENANT, SOURCE, stream, BATCH)}",),
        "12" * 32,
    )


CHECKPOINT = Checkpoint(
    StreamOutcome("orders", "read", 2, 3, 2, logs={"records_read_again": 1}),
    StreamState("2026-03-05T00:00:00Z", frozenset({"3f" * 16})),
    [stored("orders"), stored("orders-lines")],
)


def doc() -> dict[str, Any]:
    return to_json(CHECKPOINT, tenant_id=TENANT, source_id=SOURCE, batch_id=BATCH, sync_run_id=RUN)


def read(d: Any, **over: str) -> Checkpoint:
    args = {
        "bucket": BUCKET,
        "tenant_id": TENANT,
        "source_id": SOURCE,
        "batch_id": BATCH,
        "sync_run_id": RUN,
        "stream": "orders",
        **over,
    }
    return from_json(d, **args)


def test_a_checkpoint_comes_back_as_it_was_written() -> None:
    assert read(json.loads(json.dumps(doc()))) == CHECKPOINT
    empty = Checkpoint(StreamOutcome("customers", "empty", pages=1), None, [])
    d = to_json(empty, tenant_id=TENANT, source_id=SOURCE, batch_id=BATCH, sync_run_id=RUN)
    assert read(d, stream="customers") == empty


def test_a_checkpoint_lives_beside_its_batch() -> None:
    assert checkpoint_key(TENANT, SOURCE, BATCH, "orders") == (
        f"tenants/{TENANT}/bronze/{SOURCE}/_checkpoints/batch={BATCH}/orders.json"
    )


def test_a_checkpoint_holds_no_record() -> None:
    text = json.dumps(doc())
    assert set(doc()) == {
        "checkpoint_version",
        "tenant_id",
        "source_id",
        "batch_id",
        "sync_run_id",
        "outcome",
        "state",
        "tables",
    }
    assert (
        "1200" not in text and "Pune" not in text
    )  # what the manifest says: names, counts, hashes, the cursor


def _broken(change: str) -> Any:
    d = copy.deepcopy(doc())
    match change:
        case "version":
            d["checkpoint_version"] = 2
        case "not a document":
            return ["orders"]
        case "outcome":
            del d["outcome"]["status"]
        case "state":
            d["state"] = {"v": 99}
        case "failed":
            d["outcome"]["status"] = "failed"
        case "table elsewhere":
            d["tables"][0]["bronze_uri"] = (
                f"s3://{BUCKET}/{bronze_prefix(TENANT, SOURCE, 'orders', 'batch-0')}"
            )
        case "another tenant's table":
            d["tables"][0]["bronze_uri"] = (
                f"s3://{BUCKET}/{bronze_prefix('t_other', SOURCE, 'orders', BATCH)}"
            )
        case "landing elsewhere":
            d["tables"][1]["landing_uris"] = [f"s3://{BUCKET}/{landing_key(TENANT, SOURCE, 'orders', 'x')}"]
        case "another stream's table":
            d["tables"][1]["table"]["stream"] = "customers"
        case "a part missing a field":
            del d["tables"][0]["table"]["parts"][0]["sha256"]
    return d


@pytest.mark.parametrize(
    "change",
    [
        "version",
        "not a document",
        "outcome",
        "state",
        "failed",
        "table elsewhere",
        "another tenant's table",
        "landing elsewhere",
        "another stream's table",
        "a part missing a field",
    ],
)
def test_a_checkpoint_that_is_not_what_the_worker_wrote_is_refused(change: str) -> None:
    with pytest.raises(CheckpointError):
        read(_broken(change))


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"sync_run_id": "run-2"}, "another run"),
        ({"source_id": "src-2"}, "another source"),
        ({"tenant_id": "t_ef56ab78"}, "another tenant"),
        ({"batch_id": "batch-2"}, "another batch"),
        ({"stream": "customers"}, "another stream"),
    ],
)
def test_a_checkpoint_is_believed_only_for_its_own_sync(over: dict[str, str], why: str) -> None:
    with pytest.raises(CheckpointError):
        read(doc(), **over)


def test_only_this_runs_earlier_attempts_are_resumed() -> None:
    details = [
        {"stream": "x", "batch_id": "b3", "done": {"orders": "b1", "customers": "b2", "refunds": "b9"}}
    ]
    assert resumable(details, {"b1", "b2"}) == {"orders": "b1", "customers": "b2"}
    assert resumable(details, set()) == {}  # a first attempt resumes nothing
    assert resumable([], {"b1"}) == {}
    assert resumable(["junk"], {"b1"}) == {}
    assert (
        resumable([{"stream": "", "pages": 0, "records": 0}], {"b1"}) == {}
    )  # a heartbeat from before (P4-T4b)
    assert resumable([{"done": ["orders"]}], {"b1"}) == {}
    assert resumable([{"done": {"orders": 7, "c": "b1"}}], {"b1"}) == {"c": "b1"}
