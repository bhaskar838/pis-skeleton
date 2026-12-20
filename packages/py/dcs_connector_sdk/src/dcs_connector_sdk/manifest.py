"""The Ingestion Manifest v1 of an API batch (P4-T4a2, ADR-0116 §7, ADR-0017).

What a sync wrote, in the contract the registry reads for every channel. As for a file, each Bronze table is an
entry, named by its dataset (``payments``, ``payments-notes``: the same in every batch, ADR-0119), with its table
locator (``{"stream": "payments", "path": "$[*]"}``, children adding ``parent``). The entries of a stream share its
landing file. Only the stream's own table carries the stream's ``primary_key``, ``cursor_field`` and
``state_after``: the state the next incremental sync starts from, cursor and hashed keys only, never a value.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from dcs_connector_sdk.bronze import BronzeTable
from dcs_connector_sdk.state import StreamState
from dcs_contracts.connector_spec import ConnectorSpec
from dcs_contracts.manifest import MANIFEST_VERSION, Manifest, Producer, Stream, Window, validate_manifest


@dataclass(frozen=True)
class StoredTable:
    """A Bronze table once uploaded: where its parts are, and its stream's landing files."""

    table: BronzeTable
    bronze_uri: str  # the prefix holding its parts, ending in "/"
    landing_uris: tuple[str, ...]
    landing_sha256: str | None = None  # of the stream's landing file, when it has one


def timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def api_manifest(
    *,
    batch_id: str,
    tenant_id: str,
    source_id: str,
    spec: ConnectorSpec,
    extracted_at: datetime,
    window: Window,
    tables: Sequence[StoredTable],
    states: Mapping[str, StreamState],
    producer: Producer,
    consent_record_id: str | None,
) -> Manifest:
    """The batch's manifest, validated against the contract (``ManifestError`` when it does not fit)."""
    by_stream = {s["name"]: s for s in spec["streams"]}
    entries: list[Stream] = []
    seen: set[str] = set()
    for stored in tables:
        table = stored.table
        stream = by_stream.get(table.stream)
        if stream is None:
            raise ValueError("a table of a stream the connector does not have")
        if table.dataset in seen:  # the registry keeps one dataset per name and batch
            raise ValueError("two of the batch's tables have one dataset name")
        seen.add(table.dataset)
        entry: Stream = {
            "stream": table.dataset,
            "source_locator": dict(table.locator),
            "landing_uris": list(stored.landing_uris),
            "bronze_uri": stored.bronze_uri,
            "row_count": table.row_count,
            "schema_snapshot_hash": table.schema_hash,
            "checksums": {"bronze": table.checksum},
            "warnings": list(table.warnings),
        }
        if stored.landing_sha256 is not None:
            entry["checksums"]["landing"] = "sha256:" + stored.landing_sha256
        if table.name == table.stream:  # the stream's own table, not a child
            entry["primary_key"] = list(stream["primary_key"])
            entry["cursor_field"] = stream["cursor_field"]
            if table.stream in states:
                entry["state_after"] = states[table.stream].to_json()
        entries.append(entry)
    return validate_manifest(
        {
            "manifest_version": MANIFEST_VERSION,
            "batch_id": batch_id,
            "tenant_id": tenant_id,
            "source_id": source_id,
            "channel": "API",
            "connector": {"id": spec["connector"], "version": spec["version"]},
            "extracted_at": timestamp(extracted_at),
            "window": window,
            "streams": entries,
            "consent_record_id": consent_record_id,
            "producer": producer,
        }
    )
