"""Checkpoints (ADR-0126): a sync resumes where a killed attempt stopped, and registers no row twice.

Each stream, once read, is stored at once (its landing file and Bronze parts, under the attempt's batch) and a
checkpoint beside them says so: ``bronze/<source>/_checkpoints/batch=<batch>/<stream>.json`` holds the stream's
outcome, state and stored tables. That is what the manifest will say of it: names, counts, hashes and the cursor, no
record. The extract heartbeats which streams are done and under which batch (``done``: stream → batch). A stream
that stored nothing gets no checkpoint: a sync with nothing new keeps nothing (ADR-0117), and a retry reads it again.

A retried attempt reads the last heartbeat's ``done``, takes each named stream's checkpoint and reads only the
others. It still writes under its own batch: a stream that a killed attempt was storing when it died is read again
into the new prefix, never beside the parts it left there, which no manifest names. The manifest then names each
finished stream where it was stored. So no prefix ever holds two readings of a stream, and the registry, which reads
every part under a ``bronze_uri``, reads each row once. A checkpoint is believed only for this run's earlier attempts,
this tenant, source, batch and stream, and only where its URIs are that batch's own; one that cannot be read is
read again instead.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from acquire_worker.contracts import StreamOutcome
from acquire_worker.storage import bronze_prefix, landing_key
from dcs_connector_sdk.bronze import BronzePart, BronzeTable
from dcs_connector_sdk.manifest import StoredTable
from dcs_connector_sdk.state import StateError, StreamState

CHECKPOINT_VERSION = 1
KEPT = ("read", "empty")  # a failed stream is read again


class CheckpointError(ValueError):
    """A checkpoint that is not this stream's, or not one the worker wrote."""


@dataclass(frozen=True)
class Checkpoint:
    outcome: StreamOutcome
    state: StreamState | None
    tables: list[StoredTable]


def resumable(details: Sequence[Any], earlier_batches: set[str]) -> dict[str, str]:
    """The streams an earlier attempt finished, and the batch each was stored under, from its last heartbeat."""
    if not details or not isinstance(details[0], Mapping):
        return {}
    done = details[0].get("done")
    if not isinstance(done, Mapping):
        return {}
    return {
        stream: batch
        for stream, batch in done.items()
        if isinstance(stream, str) and isinstance(batch, str) and batch in earlier_batches
    }


def to_json(
    checkpoint: Checkpoint, *, tenant_id: str, source_id: str, batch_id: str, sync_run_id: str
) -> dict[str, Any]:
    return {
        "checkpoint_version": CHECKPOINT_VERSION,
        "tenant_id": tenant_id,
        "source_id": source_id,
        "batch_id": batch_id,
        "sync_run_id": sync_run_id,
        "outcome": dataclasses.asdict(checkpoint.outcome),
        "state": None if checkpoint.state is None else checkpoint.state.to_json(),
        "tables": [
            {
                "table": dataclasses.asdict(t.table),
                "bronze_uri": t.bronze_uri,
                "landing_uris": list(t.landing_uris),
                "landing_sha256": t.landing_sha256,
            }
            for t in checkpoint.tables
        ],
    }


def from_json(
    doc: Any, *, bucket: str, tenant_id: str, source_id: str, batch_id: str, sync_run_id: str, stream: str
) -> Checkpoint:
    if not isinstance(doc, Mapping) or doc.get("checkpoint_version") != CHECKPOINT_VERSION:
        raise CheckpointError("unknown checkpoint version")
    if (doc.get("tenant_id"), doc.get("source_id"), doc.get("batch_id"), doc.get("sync_run_id")) != (
        tenant_id,
        source_id,
        batch_id,
        sync_run_id,
    ):
        raise CheckpointError("another sync's checkpoint")
    try:
        outcome = StreamOutcome(**doc["outcome"])
        state = None if doc.get("state") is None else StreamState.from_json(doc["state"])
        tables = [_table(entry) for entry in doc["tables"]]
    except (KeyError, TypeError, StateError):
        raise CheckpointError("a checkpoint that cannot be read") from None
    if outcome.stream != stream or outcome.status not in KEPT:
        raise CheckpointError("another stream's checkpoint")
    landing = f"s3://{bucket}/{landing_key(tenant_id, source_id, stream, batch_id)}"
    for t in tables:
        prefix = f"s3://{bucket}/{bronze_prefix(tenant_id, source_id, t.table.dataset, batch_id)}"
        if t.table.stream != stream or t.bronze_uri != prefix:
            raise CheckpointError("a table stored elsewhere")
        if t.landing_uris != (landing,):
            raise CheckpointError("a landing file stored elsewhere")
    return Checkpoint(outcome, state, tables)


def _table(entry: Mapping[str, Any]) -> StoredTable:
    table = dict(entry["table"])
    table["parts"] = [BronzePart(**p) for p in table["parts"]]
    return StoredTable(
        BronzeTable(**table),
        entry["bronze_uri"],
        tuple(entry["landing_uris"]),
        entry.get("landing_sha256"),
    )
