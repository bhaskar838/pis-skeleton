"""The Tenant Pipeline Spec (SPEC §6.5, §17.8; plan D10, ADR-0068): which mapping each dataset loads with.

A TPS version is one JSON document per tenant and change, kept in ``mapping.tps_version`` (tenant schema 0005). TPS
schema 1.0 holds what Phase 2 builds: the CBM version and, for every dataset with a live Mapping Spec version
(``AUTO_ACCEPTED`` or ``ACCEPTED``), that version and its hash. Entity resolution, data quality, graph and events
come with their phases, each with a new TPS schema version.

* ``spec_hash``: what a Mapping Spec version computes: its document without ``status``, ``version``, ``confidence``
  and ``provenance``. A copy of an older version (a restore) has the older version's hash.
* ``content_hash``: the TPS schema, the CBM version and each dataset's spec hash. It names what a replay builds,
  whatever the version number: the same hash over the same Bronze gives the same core rows.
* ``bump``: the next version number: major when the CBM version changes, minor when the datasets change (one added
  or left out), patch otherwise (a dataset's mapping changed, or a new version of it computes the same). The first
  version is 1.0.0.

``Tps.model_json_schema()`` is pinned as ``generated/tps.v1.json``: a test compares them.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

TPS_SCHEMA: Final = "1.0"
FIRST = "1.0.0"
SEMVER = r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$"  # the same rule as mapping.tps_version's check
SHA256 = r"^sha256:[0-9a-f]{64}$"
NOT_COMPUTED = ("status", "version", "confidence", "provenance")  # a spec's keys that change no row

Hash = Annotated[str, Field(pattern=SHA256)]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TpsDataset(_Frozen):
    """A dataset of the pipeline and the Mapping Spec version it loads with."""

    dataset_id: uuid.UUID
    batch_id: uuid.UUID
    source_id: str = Field(min_length=1)
    stream: str
    target_entity: str = Field(min_length=1)
    mapping_spec_id: uuid.UUID
    mapping_spec_version: int = Field(ge=1)
    spec_hash: Hash


class TpsSource(_Frozen):
    """A source and its streams that have datasets in the pipeline (schedules come with connectors)."""

    source_id: str = Field(min_length=1)
    streams: tuple[str, ...]


class Tps(_Frozen):
    """One version of a tenant's pipeline."""

    tps_schema: Literal["1.0"] = TPS_SCHEMA
    tps_version: Annotated[str, Field(pattern=SEMVER)]
    hash: Hash
    cbm_version: str = Field(min_length=1)
    sources: tuple[TpsSource, ...]
    datasets: tuple[TpsDataset, ...]

    def same_pipeline(self, cbm_version: str, datasets: Iterable[TpsDataset]) -> bool:
        """Whether ``datasets`` under ``cbm_version`` are this version's: the same spec versions, not only the same
        hash."""
        return self.cbm_version == cbm_version and self.datasets == ordered(datasets)


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def spec_hash(document: Mapping[str, Any]) -> str:
    """The hash of what a Mapping Spec version computes."""
    return sha256({k: v for k, v in document.items() if k not in NOT_COMPUTED})


def ordered(datasets: Iterable[TpsDataset]) -> tuple[TpsDataset, ...]:
    return tuple(sorted(datasets, key=lambda d: str(d.dataset_id)))


def content_hash(cbm_version: str, datasets: Iterable[TpsDataset]) -> str:
    return sha256(
        {
            "tps_schema": TPS_SCHEMA,
            "cbm_version": cbm_version,
            "datasets": [[str(d.dataset_id), d.spec_hash] for d in ordered(datasets)],
        }
    )


def bump(previous: Tps | None, cbm_version: str, datasets: Iterable[TpsDataset]) -> str:
    """The version number after ``previous`` for this pipeline."""
    if previous is None:
        return FIRST
    major, minor, patch = (int(part) for part in previous.tps_version.split("."))
    if cbm_version != previous.cbm_version:
        return f"{major + 1}.0.0"
    if {d.dataset_id for d in datasets} != {d.dataset_id for d in previous.datasets}:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def document(version: str, cbm_version: str, datasets: Iterable[TpsDataset]) -> Tps:
    """The TPS version ``version`` of this pipeline, with its hash and sources."""
    items = ordered(datasets)
    streams: dict[str, set[str]] = {}
    for d in items:
        streams.setdefault(d.source_id, set()).add(d.stream)
    return Tps(
        tps_version=version,
        hash=content_hash(cbm_version, items),
        cbm_version=cbm_version,
        sources=tuple(TpsSource(source_id=s, streams=tuple(sorted(streams[s]))) for s in sorted(streams)),
        datasets=items,
    )


def json_schema() -> dict[str, Any]:
    """The TPS v1 JSON Schema (``generated/tps.v1.json``)."""
    schema = Tps.model_json_schema()
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:dcs-pis:internal:tps:v1",
        **schema,
    }
