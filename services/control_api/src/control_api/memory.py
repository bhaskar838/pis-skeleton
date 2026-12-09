"""Mapping Memory's Control DB side (P2-T8b2, ADR-0063 §4): what the mapping worker remembers of accepted fields.

The mapping worker (``dcs_control_mapping``) writes one row per field of a version a person accepted, in the
organisation's scope (row-level security, migration 0011). A row holds metadata only: the source column's header,
semantic type and a signature without values, the CBM field it became, and the column's embedding from the worker's
local model. Writing is idempotent: a version's fields are written once, whatever retries the decision sees.

Like ``control_api.llm`` for the Model Gateway, this module never imports the embedding model: the worker brings the
vectors.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

from control_api.db import Database

DIMENSIONS = 384  # the column's width in migration 0011


@dataclass(frozen=True)
class Remembered:
    """One accepted field, as Mapping Memory keeps it."""

    entity: str
    field: str
    column: str  # the header as the file had it
    semantic_type: str | None
    signature: dict[str, Any]  # no values: type, PII class, shares, format
    embedding: Sequence[float]


def _vector(values: Sequence[float]) -> str:
    if len(values) != DIMENSIONS:
        raise ValueError(f"an embedding has {DIMENSIONS} dimensions, not {len(values)}")
    return "[" + ",".join(f"{float(v):.7g}" for v in values) + "]"


@dataclass
class MappingMemory:
    db: Database  # the Control DB as dcs_control_mapping

    async def remember(
        self, org_id: uuid.UUID, spec_id: uuid.UUID, rows: Sequence[Remembered], *, model: str
    ) -> int:
        """Keep the accepted version's fields; the number written now (0 when an earlier attempt wrote them)."""
        if not rows:
            return 0
        written = 0
        async with self.db.org_tx(org_id, None) as session:
            for row in rows:
                result = await session.execute(
                    text(
                        "INSERT INTO mapping_memory (org_id, spec_id, entity, field, column_name, semantic_type, "
                        "signature, embedding, model) VALUES (:org, :spec, :entity, :field, :column, :semantic, "
                        "CAST(:signature AS jsonb), CAST(:embedding AS vector), :model) ON CONFLICT DO NOTHING"
                    ),
                    {
                        "org": org_id,
                        "spec": spec_id,
                        "entity": row.entity,
                        "field": row.field,
                        "column": row.column,
                        "semantic": row.semantic_type,
                        "signature": json.dumps(row.signature, sort_keys=True),
                        "embedding": _vector(row.embedding),
                        "model": model,
                    },
                )
                written += result.rowcount or 0  # type: ignore[attr-defined]
        return written
