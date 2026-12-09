"""Mapping Memory's Control DB side (ADR-0063 §5) on a real Control DB with pgvector: the mapping worker's role writes
an organisation's accepted fields once (P2-T8b2) and recalls the closest, its own and, when enough others agree, other
organisations' (P2-T8c)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from control_api.db import Database
from control_api.memory import DIMENSIONS, MappingMemory, Recalled, Remembered

pytestmark = pytest.mark.integration

MODEL = "BAAI/bge-small-en-v1.5@test"


def axis(i: int) -> list[float]:
    """A unit vector along dimension ``i``: two of them are as far apart as vectors get."""
    return [1.0 if d == i else 0.0 for d in range(DIMENSIONS)]


def row(field: str, column: str, i: int, *, entity: str = "party") -> Remembered:
    return Remembered(entity, field, column, "phone" if field == "phone" else None, {"type": "text"}, axis(i))


async def test_an_accepted_versions_fields_are_written_once(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Memory A", "IN")
    _, b = await control.signup("Memory B", "IN")
    org_a, org_b, spec = uuid.UUID(a["id"]), uuid.UUID(b["id"]), uuid.uuid4()
    db = Database(cluster.control("dcs_control_mapping"), pool_size=1)
    try:
        memory = MappingMemory(db)
        rows = [row("phone", "Mobile No.", 0), row("display_name", "Name", 1), row("email", "E-mail", 2)]
        assert await memory.remember(org_a, spec, rows, model=MODEL) == 3
        assert await memory.remember(org_a, spec, rows, model=MODEL) == 0  # a retry writes nothing twice
        assert await memory.remember(org_a, spec, [], model=MODEL) == 0
        assert await memory.remember(org_b, uuid.uuid4(), rows[:1], model=MODEL) == 1

        async with db.org_tx(org_a, None) as s:  # the nearest remembered column to one like "Mobile No."
            near = (
                await s.execute(
                    text(
                        "SELECT field, column_name, semantic_type, signature, model, "
                        "1 - (embedding <=> CAST(:q AS vector)) AS similarity "
                        "FROM mapping_memory ORDER BY embedding <=> CAST(:q AS vector) LIMIT 2"
                    ),
                    {"q": "[" + ",".join(str(v) for v in [0.9, 0.1] + [0.0] * (DIMENSIONS - 2)) + "]"},
                )
            ).all()
        assert [(r.field, r.column_name, r.semantic_type, r.signature, r.model) for r in near] == [
            ("phone", "Mobile No.", "phone", {"type": "text"}, MODEL),
            ("display_name", "Name", None, {"type": "text"}, MODEL),
        ]
        assert near[0].similarity > near[1].similarity
        async with db.org_tx(org_b, None) as s:  # each organisation sees its own memories only
            assert (await s.execute(text("SELECT count(*) FROM mapping_memory"))).scalar_one() == 1
    finally:
        await db.dispose()


async def test_a_field_name_or_vector_that_does_not_fit_is_refused(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Memory Refused", "IN")
    org = uuid.UUID(a["id"])
    db = Database(cluster.control("dcs_control_mapping"), pool_size=1)
    try:
        memory = MappingMemory(db)
        with pytest.raises(ValueError, match="384 dimensions"):
            await memory.remember(
                org, uuid.uuid4(), [replace(row("phone", "Mobile", 0), embedding=[1.0])], model=MODEL
            )
        with pytest.raises(DBAPIError, match="mapping_memory_field_check"):  # the CBM's names only
            await memory.remember(org, uuid.uuid4(), [row("Phone; DROP", "Mobile", 0)], model=MODEL)
        async with db.org_tx(org, None) as s:  # nothing of either was kept
            assert (await s.execute(text("SELECT count(*) FROM mapping_memory"))).scalar_one() == 0
    finally:
        await db.dispose()


def leaning(i: int, j: int, weight: float) -> list[float]:
    """Mostly along ``i``, a little along ``j``: close to ``axis(i)``, not equal to it."""
    v = [0.0] * DIMENSIONS
    v[i], v[j] = 1.0, weight
    return v


async def test_recall_finds_the_organisations_own_and_what_enough_others_agree_on(
    control: Any, cluster: Any
) -> None:
    """P2-T8c: the organisation's own rows come first; another organisation's count only once ``shared_orgs`` of
    them accepted the field, and then without a header or an organisation; another model's vectors never count."""
    orgs = []
    for n in range(4):
        _, org = await control.signup(f"Recall {n}", "IN")
        orgs.append(uuid.UUID(org["id"]))
    me, others = orgs[0], orgs[1:]
    model = f"bge-small@{uuid.uuid4().hex[:8]}"  # this test's rows only, whatever other tests kept
    db = Database(cluster.control("dcs_control_mapping"), pool_size=1)
    try:
        memory = MappingMemory(db)
        await memory.remember(me, uuid.uuid4(), [row("phone", "Mob X", 0)], model=model)
        for i, org in enumerate(others):  # three others mapped a column like axis 1 to party.email
            await memory.remember(org, uuid.uuid4(), [row("email", f"Mail {i}", 1)], model=model)
        await memory.remember(others[0], uuid.uuid4(), [row("display_name", "Client", 2)], model=model)
        await memory.remember(me, uuid.uuid4(), [row("email", "E", 3)], model="another-model@1")

        q = [axis(0), leaning(1, 5, 0.1), axis(2), axis(3)]
        found = await memory.recall(me, q, model=model, min_similarity=0.9, shared_orgs=3)
        assert found[0] == [Recalled("party", "phone", 1.0)]
        assert [(r.entity, r.field, r.orgs) for r in found[1]] == [("party", "email", 3)]
        assert 0.99 < found[1][0].similarity < 1.0
        assert found[2] == []  # one other organisation is not enough
        assert found[3] == []  # another model's vector
        stricter = await memory.recall(me, q, model=model, min_similarity=0.9, shared_orgs=4)
        assert stricter[1] == []
        own_only = await memory.recall(me, q, model=model, min_similarity=0.9, shared_orgs=0)
        assert own_only == [[Recalled("party", "phone", 1.0)], [], [], []]
        far = await memory.recall(me, [leaning(0, 6, 1.0)], model=model, min_similarity=0.9, shared_orgs=3)
        assert far == [[]]  # cosine 0.71: not close enough
        # An organisation that accepted the field itself gets its own memory of it, not the others' again.
        theirs = await memory.recall(others[0], [axis(1)], model=model, min_similarity=0.9, shared_orgs=2)
        assert [(r.entity, r.field, r.orgs) for r in theirs[0]] == [("party", "email", 0)]
    finally:
        await db.dispose()
