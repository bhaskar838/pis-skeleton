"""Mapping Memory's Control DB side (ADR-0063 §5): what the mapping worker remembers of accepted fields.

* ``remember`` (P2-T8b2): the mapping worker (``dcs_control_mapping``) writes one row per field of a version a person
  accepted, in the organisation's scope (row-level security, migration 0011). A row holds metadata only: the source
  column's header, semantic type and a signature without values, the CBM field it became, and the column's
  embedding from the worker's local model. Writing is idempotent: a version's fields are written once, whatever
  retries the decision sees.
* ``recall`` (P2-T8c): for each of a dataset's columns, the fields accepted before for columns this close: the
  organisation's own rows, read under its scope, and other organisations' through ``mapping_memory_shared``
  (migration 0012), which answers with the entity, the field, the similarity and how many organisations, never a
  header or an organisation, and only when enough organisations agree. Only vectors of the same model are compared.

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


@dataclass(frozen=True)
class Recalled:
    """A field accepted before for a column like the one asked about."""

    entity: str
    field: str
    similarity: float  # the cosine of the two columns' embeddings
    orgs: int = 0  # 0: this organisation's own; else how many other organisations accepted it


NEAREST = 20  # an organisation's own rows read per column before keeping each field's closest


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

    async def recall(
        self,
        org_id: uuid.UUID,
        vectors: Sequence[Sequence[float]],
        *,
        model: str,
        min_similarity: float,
        shared_orgs: int,
        k: int = 5,
    ) -> list[list[Recalled]]:
        """For each vector, the fields accepted for columns at least ``min_similarity`` close, closest first, at most
        ``k`` of each kind: the organisation's own, then other organisations' (only when ``shared_orgs`` of them
        agree; 0 asks no other organisation)."""
        found: list[list[Recalled]] = []
        async with self.db.org_tx(org_id, None) as session:
            for values in vectors:
                q = _vector(values)
                own: dict[tuple[str, str], Recalled] = {}
                rows = await session.execute(
                    text(
                        "SELECT entity, field, 1 - (embedding <=> CAST(:q AS vector)) AS similarity "
                        "FROM mapping_memory WHERE model = :model "
                        "ORDER BY embedding <=> CAST(:q AS vector) LIMIT :n"
                    ),
                    {"q": q, "model": model, "n": NEAREST},
                )
                for row in rows:
                    if row.similarity >= min_similarity and (row.entity, row.field) not in own:
                        own[(row.entity, row.field)] = Recalled(
                            row.entity, row.field, round(row.similarity, 4)
                        )
                near = list(own.values())[:k]
                if shared_orgs > 0:
                    shared = await session.execute(
                        text(
                            "SELECT entity, field, similarity, orgs "
                            "FROM mapping_memory_shared(CAST(:q AS vector), :model, :orgs, :min, :k)"
                        ),
                        {"q": q, "model": model, "orgs": shared_orgs, "min": min_similarity, "k": k},
                    )
                    near += [
                        Recalled(r.entity, r.field, round(float(r.similarity), 4), r.orgs)
                        for r in shared
                        if (r.entity, r.field) not in own
                    ]
                found.append(near)
        return found
