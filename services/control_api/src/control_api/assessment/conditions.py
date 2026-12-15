"""Requirement and factor conditions over the DRP and the Business Profile (§7.3, ADR-0082, ADR-0091).

A condition is a test ``{path, op, value}`` or ``all`` / ``any`` / ``not`` of conditions. A path reads the DRP, or the
Business Profile when it starts with ``profile.``. A path that does not resolve, or resolves to null (the DRP's "not
known"), is missing: a missing path fails every test but ``exists: false``.

``needs`` says what a failing condition lacks, as needs that must all be met, each met by any one of its gaps (a
conjunction of disjunctions). A gap is one test that must start holding, or, under ``not``, stop holding. Unlock hints
and the Locked explanation are read from it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

PROFILE: Final = "profile."
MAX_NEEDS: Final = 20  # beyond this, an `any` folds its alternatives into one need (weaker, never wrong)


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


MISSING: Final = _Missing()


@dataclass(frozen=True)
class Facts:
    """What conditions read: one tenant's DRP and its organisation's Business Profile."""

    drp: Mapping[str, Any]
    profile: Mapping[str, Any]

    def get(self, path: str) -> Any:
        """The value at a dotted path, or ``MISSING``."""
        if path.startswith(PROFILE):
            node: Any = self.profile
            parts = path.removeprefix(PROFILE).split(".")
        else:
            node = self.drp
            parts = path.split(".")
        for part in parts:
            if not isinstance(node, Mapping) or part not in node:
                return MISSING
            node = node[part]
        return MISSING if node is None else node


@dataclass(frozen=True)
class Gap:
    """One test that must start holding (``negated`` False) or stop holding (True). ``actual`` is the value now, None
    when the path is missing."""

    path: str
    op: str
    value: Any
    negated: bool
    actual: Any

    @property
    def key(self) -> str:
        return json.dumps([self.path, self.op, self.value, self.negated], sort_keys=True, default=str)


Need = tuple[Gap, ...]


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _same(a: Any, b: Any) -> bool:
    """JSON equality: true is not 1, and 1 is 1.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        return bool(a == b)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return type(a) is type(b) and bool(a == b)


def _member(item: Any, items: Iterable[Any]) -> bool:
    return any(_same(item, other) for other in items)


def passes(test: Mapping[str, Any], facts: Facts) -> bool:
    """Whether one test holds."""
    op, value = test["op"], test["value"]
    actual = facts.get(test["path"])
    if op == "exists":
        return (actual is not MISSING) is value
    if actual is MISSING:
        return False
    if op == "eq":
        return _same(actual, value)
    if op == "ne":
        return not _same(actual, value)
    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_number(actual) and _is_number(value)):
            return False
        a, v = float(actual), float(value)
        return {"gt": a > v, "gte": a >= v, "lt": a < v, "lte": a <= v}[op]
    if op == "in":
        return isinstance(value, list) and _member(actual, value)
    if op in ("contains_any", "contains_all"):
        if not (isinstance(actual, list) and isinstance(value, list) and value):
            return False
        found = [_member(v, actual) for v in value]
        return any(found) if op == "contains_any" else all(found)
    return False  # an operator the registry would have refused


def holds(condition: Mapping[str, Any], facts: Facts) -> bool:
    if "path" in condition:
        return passes(condition, facts)
    if "all" in condition:
        return all(holds(c, facts) for c in condition["all"])
    if "any" in condition:
        return any(holds(c, facts) for c in condition["any"])
    if "not" in condition:
        return not holds(condition["not"], facts)
    return False


def _gap(test: Mapping[str, Any], facts: Facts, *, negated: bool) -> Gap:
    actual = facts.get(test["path"])
    return Gap(test["path"], test["op"], test["value"], negated, None if actual is MISSING else actual)


def _tidy(needs: Iterable[Need]) -> list[Need]:
    """Each need's gaps without repeats; no repeated need, and none that another need's gaps already imply."""
    seen: dict[frozenset[str], Need] = {}
    for need in needs:
        unique = tuple({g.key: g for g in need}.values())
        if unique:
            seen.setdefault(frozenset(g.key for g in unique), unique)
    keys = list(seen)
    return [seen[k] for k in keys if not any(other < k for other in keys)]


def _either(alternatives: Sequence[list[Need]]) -> list[Need]:
    """Needs met when any one alternative's needs are all met (distributed, folded beyond ``MAX_NEEDS``)."""
    options = [a for a in alternatives if a]  # an alternative that can never be met adds no way out
    if not options:
        return []
    result: list[Need] = [()]
    for option in options:
        result = _tidy(a + b for a in result for b in option)
        if len(result) > MAX_NEEDS:
            return _tidy([tuple(g for o in options for need in o for g in need)])
    return result


def _needs(node: Mapping[str, Any], facts: Facts) -> list[Need]:
    """What makes a failing condition hold."""
    if "path" in node:
        return [(_gap(node, facts, negated=False),)]
    if "all" in node:
        return _tidy(n for c in node["all"] if not holds(c, facts) for n in _needs(c, facts))
    if "any" in node:
        return _either([_needs(c, facts) for c in node["any"]])
    if "not" in node:
        return _breaks(node["not"], facts)
    return []


def _breaks(node: Mapping[str, Any], facts: Facts) -> list[Need]:
    """What makes a holding condition fail."""
    if "path" in node:
        return [(_gap(node, facts, negated=True),)]
    if "all" in node:
        return _either([_breaks(c, facts) for c in node["all"]])
    if "any" in node:
        return _tidy(n for c in node["any"] if holds(c, facts) for n in _breaks(c, facts))
    if "not" in node:
        return _needs(node["not"], facts)
    return []  # pragma: no cover - only a holding condition is broken, and a node of no known kind never holds


def top_level(condition: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The requirements a person reads one by one (T-03): the root ``all``'s conditions, else the root alone."""
    if set(condition) == {"all"}:
        return list(condition["all"])
    return [condition]


def needs(condition: Mapping[str, Any], facts: Facts) -> tuple[Need, ...]:
    """Empty when the condition holds; otherwise what it lacks (all needs, each met by any of its gaps)."""
    return () if holds(condition, facts) else tuple(_needs(condition, facts))
