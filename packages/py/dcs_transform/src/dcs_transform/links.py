"""References between the streams of one source (ADR-0193): what a reference to another stream's record needs to know.

``ref_of(entity, "stream", key)`` is an ID the compiler makes from the key alone, so nothing here is looked up per row.
What can go wrong is the other stream's mapping: a person changes what it makes, or how it makes its source key, and the
reference would name a record that no longer is. ``live`` reads what the mappings of the streams make now, and the
compiler compares each link with it (``compiler.ParentSpec``). ``holds`` says the same of a stored spec, so a decision
about one table can tell which others' rows have to be loaded again.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import asyncpg

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef, FieldType
from dcs_contracts.mapping_spec import ATTRIBUTE, LIVE
from dcs_dsl import DslError, key_shape, parse, reference
from dcs_transform.compiler import PSEUDONYMOUS, ParentSpec, columns_in, expressions, keyed_ids

ENTITIES: Mapping[str, EntityDef] = {e.table: e for e in CBM.entities}


def linked_streams(doc: Mapping[str, Any]) -> set[str]:
    """The streams a spec's references name. What cannot be read names none: the compiler says what is wrong."""
    found: set[str] = set()
    try:
        for text in expressions(doc):
            try:
                ref = reference(parse(text))
            except DslError:
                continue
            if ref is not None and ref.stream is not None:
                found.add(ref.stream)
    except (AttributeError, KeyError, TypeError):  # not a spec at all
        return set()
    return found


def holds(doc: Mapping[str, Any], stream: str, parent: ParentSpec | None) -> tuple[bool, ...]:
    """For each of a spec's references to ``stream``, whether ``parent`` makes the record it names. A stream without a
    mapping is taken at the reference's word, as a load takes it."""
    found: list[bool] = []
    for text in expressions(doc):
        try:
            ref = reference(parse(text))
        except DslError:
            continue
        if ref is not None and ref.stream == stream and ref.key is not None:
            found.append(parent is None or parent.makes(ref.entity, ref.key, ref.entity in PSEUDONYMOUS))
    return tuple(found)


def _secret_columns(doc: Mapping[str, Any], entities: Mapping[str, EntityDef]) -> set[str]:
    """The columns the spec's secret fields read."""
    children = {n: m["fields"] for n, m in (doc.get("child_mappings") or {}).items()}
    found: set[str] = set()
    for entity, fields in {doc["target_entity"]: doc["fields"], **children}.items():
        known = {f.name: f.spec.type for f in entities[entity].fields} if entity in entities else {}
        for name, item in fields.items():
            if not name.startswith(ATTRIBUTE) and known.get(name) is FieldType.SECRET:
                found.update(columns_in(parse(item["expr"])))
    return found


def parent_spec(doc: Mapping[str, Any], entities: Mapping[str, EntityDef] | None = None) -> ParentSpec | None:
    """What a stored spec makes; None when it cannot be read any more, and then says nothing about a link."""
    names = [doc["target_entity"], *doc.get("also_creates", [])]
    try:
        pk = parse(doc["source_pk"])
        secret = _secret_columns(doc, entities if entities is not None else ENTITIES)
    except DslError:
        return None
    return ParentSpec(frozenset(names), key_shape(pk), keyed_ids(names, secret, pk))


async def live(
    conn: asyncpg.Connection,
    source_id: str,
    streams: Iterable[str],
    entities: Mapping[str, EntityDef] | None = None,
) -> dict[str, ParentSpec]:
    """What the live mapping of each of a source's ``streams`` makes: that of its newest dataset with one."""
    asked: Sequence[str] = sorted(set(streams))
    if not asked:
        return {}
    rows = await conn.fetch(
        "SELECT DISTINCT ON (d.stream) d.stream, s.spec FROM mapping.mapping_spec s "
        "JOIN raw_registry.raw_dataset d ON d.id = s.dataset_id "
        "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
        "WHERE d.source_id = $1 AND d.stream = ANY($2::text[]) AND s.status = ANY($3::text[]) "
        "AND b.status = 'committed' ORDER BY d.stream, b.extracted_at DESC, b.id DESC, s.version DESC",
        source_id,
        asked,
        list(LIVE),
    )
    found: dict[str, ParentSpec] = {}
    for row in rows:
        spec = json.loads(row["spec"]) if isinstance(row["spec"], str) else row["spec"]
        parent = parent_spec(spec, entities)
        if parent is not None:
            found[row["stream"]] = parent
    return found
