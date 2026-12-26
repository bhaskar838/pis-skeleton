"""The Ingestion Manifest v1 of an API's or a database's batch (P4-T4a2, ADR-0116 §7, ADR-0017; P5-T2a, ADR-0154).

What a sync wrote, in the contract the registry reads for every channel. As for a file, each Bronze table is an
entry, named by its dataset (``payments``, ``payments-notes``: the same in every batch, ADR-0119), with its table
locator (``{"stream": "payments", "path": "$[*]"}``, children adding ``parent``). The entries of a stream share its
landing file. Only the stream's own table carries the stream's ``primary_key``, ``cursor_field`` and
``state_after``: the state the next incremental sync starts from, cursor and hashed keys only, never a value.

A database's streams are not in its connector's spec: a table's key and cursor are the ones its state names. A table's
state also holds the key values a snapshot stopped at, so the manifest does. A table made of a document's list is keyed
by the ``_key`` its items were given (``sql.nested``). Which rows of another table a table's rows belong to is there too
(ADR-0193): its foreign keys (``sql.links``), and an item's owner by ``_parent_key``. Then the manifest is version 2.0.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal

from dcs_connector_sdk.bronze import BronzeTable
from dcs_connector_sdk.sql.nested import KEY, PARENT_KEY
from dcs_connector_sdk.state import StreamState
from dcs_contracts.connector_spec import ConnectorSpec
from dcs_contracts.manifest import (
    ForeignKey,
    Manifest,
    Producer,
    Stream,
    Window,
    validate_manifest,
    version_for,
)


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
    columns = {s["name"]: (tuple(s["primary_key"]), s["cursor_field"]) for s in spec["streams"]}
    return _manifest(
        "API", columns, batch_id, tenant_id, source_id, spec, extracted_at, window, tables, states, producer,
        consent_record_id,
    )  # fmt: skip


def database_manifest(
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
    links: Mapping[str, Sequence[ForeignKey]] | None = None,
) -> Manifest:
    """A database batch's manifest: every table read has a state, which names its key and cursor. ``links``: the
    foreign keys of its streams (``sql.links.foreign_keys``)."""
    columns = {name: (state.key, state.cursor_field) for name, state in states.items()}
    return _manifest(
        "DATABASE", columns, batch_id, tenant_id, source_id, spec, extracted_at, window, tables, states, producer,
        consent_record_id, links or {},
    )  # fmt: skip


def _owner(table: BronzeTable, tables: Sequence[StoredTable], key: tuple[str, ...]) -> ForeignKey | None:
    """What an item's ``_parent_key`` names: the row, or the item of another list, that holds its list. A row told apart
    by several columns is named by all of them in one text, which no other table's mapping writes."""
    held = next((t.table for t in tables if t.table.name == table.locator.get("parent")), None)
    if held is None or held.stream != table.stream:
        return None
    named = list(key) if held.name == held.stream else [KEY]
    if len(named) != 1:
        return None
    return {"columns": [PARENT_KEY], "stream": held.dataset, "referred_columns": named}


def _manifest(
    channel: Literal["API", "DATABASE"],
    columns: Mapping[str, tuple[tuple[str, ...], str | None]],  # stream → its key and cursor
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
    links: Mapping[str, Sequence[ForeignKey]] = MappingProxyType({}),
) -> Manifest:
    entries: list[Stream] = []
    seen: set[str] = set()
    for stored in tables:
        table = stored.table
        named = columns.get(table.stream)
        if named is None:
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
            entry["primary_key"], entry["cursor_field"] = list(named[0]), named[1]
            if table.stream in states:
                entry["state_after"] = states[table.stream].to_json()
            if links.get(table.stream):
                entry["foreign_keys"] = list(links[table.stream])
        elif channel == "DATABASE" and KEY in table.columns:
            entry["primary_key"] = [KEY]
            owner = _owner(table, tables, named[0])
            if owner is not None:
                entry["foreign_keys"] = [owner]
        entries.append(entry)
    return validate_manifest(
        {
            "manifest_version": version_for(entries),
            "batch_id": batch_id,
            "tenant_id": tenant_id,
            "source_id": source_id,
            "channel": channel,
            "connector": {"id": spec["connector"], "version": spec["version"]},
            "extracted_at": timestamp(extracted_at),
            "window": window,
            "streams": entries,
            "consent_record_id": consent_record_id,
            "producer": producer,
        }
    )
