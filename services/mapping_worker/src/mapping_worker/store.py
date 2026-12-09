"""The tenant database side of a mapping, as ``<tenant>_rw``: a dataset's facts, its latest version, a new version.

* ``dataset``: the committed dataset with its profile (ADR-0021, ADR-0052) and its columns' profiles, in file order. A
  dataset whose batch is not committed, or that has no profile yet, has no facts to map.
* ``latest``: the dataset's highest version, whatever its status.
* ``insert``: the version and its audit event in one transaction. An auto-accepted version is decided at once by
  the mapping worker. ``False`` when the dataset got a version in the meantime (any unique rule: the version
  number, the ID, one live version per dataset): the caller returns that one instead.

The profile's minimum and maximum are values from the file and are not read; its most frequent values are, and
reach a prompt only through the Model Gateway's masking (plan D6, ADR-0055).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import asyncpg

from mapping_worker.facts import Column, Dataset
from mapping_worker.spec import Decision

ACTOR = "mapping-worker"
PII_CLASSES = ("none", "pii", "sensitive_pii")
AUDIT_ACTION = "mapping.spec_proposed"


@dataclass(frozen=True)
class Stored:
    spec_id: str
    version: int
    status: str
    confidence: float
    proposer: str


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def latest(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> Stored | None:
    row = await conn.fetchrow(
        "SELECT id, version, status, spec ->> 'confidence' AS confidence, proposed_by FROM mapping.mapping_spec "
        "WHERE dataset_id = $1 ORDER BY version DESC LIMIT 1",
        dataset_id,
    )
    if row is None:
        return None
    confidence = float(row["confidence"]) if row["confidence"] is not None else 0.0
    return Stored(str(row["id"]), row["version"], row["status"], confidence, row["proposed_by"])


async def dataset(conn: asyncpg.Connection, dataset_id: uuid.UUID) -> Dataset | None:
    row = await conn.fetchrow(
        "SELECT d.source_id, d.stream, d.name, d.source_locator, p.row_count, p.profile "
        "FROM raw_registry.raw_dataset d "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "JOIN raw_registry.dataset_profile p ON p.dataset_id = d.id "
        "WHERE d.id = $1 AND b.status = 'committed'",
        dataset_id,
    )
    if row is None:
        return None
    columns = await conn.fetch(
        "SELECT name, original_name, inferred_type, null_count, distinct_count, stats "
        "FROM raw_registry.column_profile WHERE dataset_id = $1 ORDER BY ordinal",
        dataset_id,
    )
    profile = _json(row["profile"]) or {}
    scanned = profile.get("scanned_rows")
    return Dataset(
        dataset_id=str(dataset_id),
        name=row["name"],
        source_id=row["source_id"],
        stream=row["stream"],
        row_count=row["row_count"],
        scanned_rows=scanned if isinstance(scanned, int) else row["row_count"],
        columns=tuple(profiled_column(c) for c in columns),
        file=file_name(_json(row["source_locator"]) or {}),
    )


def file_name(locator: Mapping[str, Any]) -> str | None:
    """The innermost file a stream came from: the last part of its archive member (``DATA/PARTIES.DBF``, a mail's
    attachment), else the uploaded file. None for a connector's stream."""
    for key in ("archive_member", "file"):
        value = locator.get(key)
        if isinstance(value, str):
            last = value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
            if last:
                return last
    return None


def profiled_column(row: Any) -> Column:
    """A ``raw_registry.column_profile`` row (or a mapping with its columns) as the mapping steps see it."""
    stats = _json(row["stats"]) or {}
    fmt = stats.get("format")
    semantic = (stats.get("semantic") or {}).get("type")
    pii = (stats.get("pii") or {}).get("class")
    top = [t.get("value") for t in stats.get("top_values") or [] if isinstance(t, dict)]
    return Column(
        name=row["name"],
        inferred_type=row["inferred_type"],
        null_count=row["null_count"],
        distinct_count=row["distinct_count"] or 0,
        original_name=row["original_name"],
        format=fmt if isinstance(fmt, str) else None,
        ambiguous=stats.get("ambiguous") is True,
        semantic=semantic if isinstance(semantic, str) else None,
        # a profile from before full-2 has no class: its values are withheld as if sensitive
        pii=pii if pii in PII_CLASSES else ("sensitive_pii" if top else "none"),
        samples=tuple(str(v) for v in top if v is not None),
    )


async def insert(
    conn: asyncpg.Connection, spec_id: uuid.UUID, decision: Decision, *, cbm_version: str
) -> bool:
    doc = decision.document
    decided_by = ACTOR if decision.status == "AUTO_ACCEPTED" else None
    details = {
        "dataset_id": doc["dataset_id"],
        "version": doc["version"],
        "status": decision.status,
        "confidence": decision.confidence,
        "proposer": decision.proposal.proposer,
        "problems": list(decision.problems),
        "notes": list(decision.notes),
    }
    async with conn.transaction():
        inserted = await conn.fetchval(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, decided_at, decided_by) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, "
            "CASE WHEN $9::text IS NULL THEN NULL ELSE now() END, $9::text) ON CONFLICT DO NOTHING RETURNING id",
            spec_id,
            uuid.UUID(doc["dataset_id"]),
            doc["version"],
            decision.status,
            doc["target_entity"],
            json.dumps(doc, ensure_ascii=False),
            cbm_version,
            decision.proposal.proposer,
            decided_by,
        )
        if inserted is None:
            return False
        await conn.execute(
            "INSERT INTO audit_local.event (actor_type, actor_id, action, target_type, target_id, details) "
            "VALUES ('system', $1, $2, 'mapping_spec', $3, $4::jsonb)",
            ACTOR,
            AUDIT_ACTION,
            str(spec_id),
            json.dumps(details, ensure_ascii=False),
        )
    return True
