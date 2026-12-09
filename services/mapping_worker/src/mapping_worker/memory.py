"""Mapping Memory, the worker's side (ADR-0063 §5): what a person's acceptance teaches the next mapping.

**Remembering** (P2-T8b2, ``remembered``).

When a person accepts a version (``mapping.record_decision``), every field that reads one column is remembered for
the organisation: the column's header, its semantic type and a signature without values (the profile's type, the
PII class, the shares of empty and of distinct cells, the format), the CBM field it became, and the column's
embedding from the worker's local model (ADR-0060). A field that reads several columns, or none (a constant), says
nothing about one column and is left out. Auto-accepted versions are not remembered: only what a person confirmed
teaches, so the worker never learns from its own guesses.

§6.4: metadata only. No cell value is remembered or embedded; the column's most frequent values, which the dataset's
facts carry for prompts, are never read here. ``control_api.memory`` writes the rows (``fuel_lines.mapping_memory``).

**Recalling** (P2-T8c, ``recalls``). A new dataset's columns are embedded the same way and ``control_api.memory``
finds the fields accepted before for columns at least ``RECALL_MIN`` close: near-identical headers only, because
below that the right field and a wrong one are about as close (ADR-0063 §5). The organisation's own acceptances count
in full; other organisations' (``fuel_lines.mapping_memory_shared_orgs`` of them at least) count ``SHARED_WEIGHT``
of their similarity. The classifier reads them as name scores (``classify.Recall``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from control_api.memory import Recalled, Remembered
from mapping_worker import names
from mapping_worker.classify import Recall, Recalls
from mapping_worker.embeddings import MODEL, REVISION
from mapping_worker.facts import Column, Dataset
from mapping_worker.proposal import columns_read
from mapping_worker.similarity import Embeds

EMBEDDING_MODEL = f"{MODEL}@{REVISION}"
DECIMALS = 3
MAX_HEADER = 300  # the table's limit; a longer header is cut
RECALL_MIN = 0.9  # near-identical headers: below it right and wrong neighbours overlap
SHARED_WEIGHT = 0.9  # other organisations' acceptances count a little less than the organisation's own


def column_text(column: Column) -> str:
    """What is embedded for a column: its header as words and its semantic type, ``"mobile no (phone)"``. Never a
    value. The type stays out (it is in the signature): with it, columns of one type crowd together, and on a test
    set of 17 renamed headers the nearest remembered column was the right one 14 times instead of 17."""
    header = names.words(column.original_name or column.name) or column.name
    return f"{header} ({column.semantic.replace('_', ' ')})" if column.semantic else header


def signature(column: Column, scanned_rows: int) -> dict[str, Any]:
    """The column's profile without values: its type, PII class and format, and how much of it is empty and
    distinct."""

    def share(count: int) -> float:
        return round(min(count / scanned_rows, 1.0), DECIMALS) if scanned_rows > 0 else 0.0

    found: dict[str, Any] = {
        "type": column.inferred_type,
        "pii": column.pii,
        "null_share": share(column.null_count),
        "distinct_share": share(column.distinct_count),
    }
    if column.format:
        found["format"] = column.format
    return found


def single_column_fields(document: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """``(entity, field, column)`` for each field of the version that reads exactly one column, the target's first,
    then its children's."""
    found: list[tuple[str, str, str]] = []
    blocks: list[tuple[str, Mapping[str, Any]]] = [(document["target_entity"], document.get("fields") or {})]
    for child, mapping in (document.get("child_mappings") or {}).items():
        blocks.append((child, mapping.get("fields") or {}))
    for entity, fields in blocks:
        for name, spec in fields.items():
            read = columns_read(str(spec.get("expr", ""))) if isinstance(spec, Mapping) else frozenset()
            if len(read) == 1:
                found.append((entity, name, next(iter(read))))
    return found


def remembered(document: Mapping[str, Any], dataset: Dataset, embedder: Embeds) -> list[Remembered]:
    """The rows Mapping Memory keeps for an accepted version of ``dataset``: one per single-column field whose column
    the dataset's profile has."""
    by_name = {c.name: c for c in dataset.columns}
    picked = [
        (entity, field, by_name[column])
        for entity, field, column in single_column_fields(document)
        if column in by_name
    ]
    if not picked:
        return []
    vectors = embedder.embed([column_text(c) for _, _, c in picked])
    return [
        Remembered(
            entity=entity,
            field=field,
            column=(column.original_name or column.name)[:MAX_HEADER],
            semantic_type=column.semantic,
            signature=signature(column, dataset.scanned_rows),
            embedding=[float(v) for v in vector],
        )
        for (entity, field, column), vector in zip(picked, vectors, strict=True)
    ]


def recalls(dataset: Dataset, found: Sequence[Sequence[Recalled]]) -> Recalls:
    """``control_api.memory.MappingMemory.recall``'s answer for the dataset's columns, in order, as the classifier
    reads it: per column, each recalled field's score, the best one where several were recalled."""
    out: dict[str, dict[tuple[str, str], Recall]] = {}
    for column, near in zip(dataset.columns, found, strict=True):
        fields: dict[tuple[str, str], Recall] = {}
        for r in near:
            score = round(r.similarity * (SHARED_WEIGHT if r.orgs else 1.0), 4)
            if score >= RECALL_MIN * (SHARED_WEIGHT if r.orgs else 1.0):
                kept = fields.get((r.entity, r.field))
                if kept is None or score > kept.score:
                    fields[(r.entity, r.field)] = Recall(min(score, 1.0), r.orgs)
        if fields:
            out[column.name] = fields
    return out
