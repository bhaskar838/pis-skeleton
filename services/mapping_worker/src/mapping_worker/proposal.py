"""A proposal: what the rules or the model say the Mapping Spec should be, with a confidence for each part.

Its overall confidence is its weakest part: the choice of entity, the source key, any one field, and an unpivot
(``UNPIVOTED``). A spec is only
auto-accepted when every part of it is sure enough (τ_auto), so one doubtful column is enough to send it to a person.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from dcs_dsl import Call, Expr, Literal, Name, parse
from mapping_worker.facts import Unpivot

UNPIVOTED = 0.85  # the most a proposal with an unpivot can be: a person checks what the cells are


@dataclass(frozen=True)
class FieldProposal:
    expr: str  # Transform DSL
    confidence: float


@dataclass(frozen=True)
class Proposal:
    proposer: str  # Mapping Spec provenance: rules:<name>@<version> or llm:<model>:<prompt>@v<N>
    target: str
    children: tuple[str, ...]
    source_pk: str
    key_confidence: float
    entity_confidence: float
    fields: Mapping[str, Mapping[str, FieldProposal]]  # entity -> field -> proposal; the target first
    notes: tuple[str, ...] = field(default=())  # why parts were left out or doubted, for the reviewer
    row_filters: tuple[str, ...] = field(default=())  # rows to leave out (Transform DSL): the rules' only
    unpivot: Unpivot | None = None  # wide period columns made rows: the rules' only

    @property
    def confidence(self) -> float:
        parts = [self.entity_confidence, self.key_confidence]
        parts += [f.confidence for entity in self.fields.values() for f in entity.values()]
        if self.unpivot is not None:
            parts.append(UNPIVOTED)
        return round(min(parts), 4)

    def entries(self) -> Iterator[tuple[str, str, FieldProposal]]:
        for entity, fields in self.fields.items():
            for name, proposal in fields.items():
                yield entity, name, proposal


def columns_read(expr: str) -> frozenset[str]:
    """The columns an expression reads (``col("...")``); empty for one that does not parse."""
    try:
        tree = parse(expr)
    except ValueError:
        return frozenset()
    found: set[str] = set()

    def walk(node: Expr) -> None:
        if isinstance(node, Call):
            if node.name == "col" and len(node.args) == 1 and isinstance(node.args[0], Literal):
                value = node.args[0].value
                if isinstance(value, str):
                    found.add(value)
            for arg in node.args:
                walk(arg)

    walk(tree)
    return frozenset(found)


def col(name: str) -> Call:
    return Call("col", (Literal(name),))


def call(name: str, *args: Expr | str) -> Call:
    """A function call; plain strings are text literals."""
    return Call(name, tuple(Literal(a) if isinstance(a, str) else a for a in args))


def ref(entity: str) -> Call:
    return Call("ref", (Name(entity),))
