"""Explanations templated from the scoring factors and the requirements' gaps (§7.3, plan D7, ADR-0091).

No model writes them. They name only what the manifest asks for, the Business Profile's option titles and the DRP's
counts: never a value from the tenant's rows. Unknown paths fall back to plain words ("more invoice data").
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any, Final

from control_api.assessment.conditions import MISSING, PROFILE, Facts, Gap, Need, passes
from dcs_cbm.entities import CBM
from dcs_contracts import business_profile

if TYPE_CHECKING:
    from control_api.assessment.scoring import Score

MAX_REASONS: Final = 3
MAX_NEEDS_SHOWN: Final = 3

REVENUE: Final = {"subscription": "subscriptions", "transactional": "one-off sales", "project": "projects"}
REVENUE_DATA: Final = {
    "subscription": "subscription or membership data",
    "transactional": "order, invoice or payment data",
    "project": "quote data",
}
FLIP: Final = {"gte": "lt", "gt": "lte", "lt": "gte", "lte": "gt", "eq": "ne", "ne": "eq"}


@dataclass(frozen=True)
class Explanation:
    code: str  # the status, or secondary_overflow
    text: str
    reasons: tuple[str, ...]  # the phrases the text was built from


@cache
def _labels() -> dict[str, str]:
    return {e.table: e.meta.label.lower() for e in CBM.entities}


def _entity(table: str) -> str:
    return _labels().get(table, table.replace("_", " "))


@cache
def _titles(field: str) -> dict[str, str]:
    try:
        return {o.code: o.label for o in business_profile.options(field)}
    except (KeyError, TypeError):
        return {}


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _n(value: float) -> str:
    if isinstance(value, int):
        return f"{value:,}"
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _count(value: float, unit: str) -> str:
    number = int(value) if float(value).is_integer() else value
    return f"{_n(number)} {unit if number == 1 else unit + 's'}"


def _join(items: Sequence[str], word: str = "and") -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} {word} {items[-1]}"


def _quoted(items: Iterable[str]) -> list[str]:
    return [f"“{i}”" for i in items]


def _matched(op: str, value: Any, actual: Any) -> list[str]:
    """The manifest's values a list matched (strings only), in the manifest's order."""
    if op in ("contains_any", "contains_all") and isinstance(value, list) and isinstance(actual, list):
        return [v for v in value if isinstance(v, str) and v in actual]
    return []


# ---------------------------------------------------------------- what a business has (held factors)


def have(test: Mapping[str, Any], facts: Facts) -> str | None:
    """A clause for a test that holds, such as "you have 26 months of invoice data"."""
    path, op, value = test["path"], test["op"], test["value"]
    actual = facts.get(path)
    if actual is MISSING:
        return None
    parts = path.split(".")
    if path.startswith(PROFILE):
        return _have_profile(path.removeprefix(PROFILE), op, value, actual)
    if parts[0] == "entities" and len(parts) >= 3:
        label, rest = _entity(parts[1]), parts[2:]
        if rest == ["history", "months"] and _is_number(actual):
            return f"you have {_count(actual, 'month')} of {label} data"
        if rest == ["rows"] and _is_number(actual):
            return f"you have {_count(actual, label + ' record')}"
        if rest == ["parties"] and _is_number(actual):
            return f"your {label} data covers {_count(actual, 'customer')}"
        if len(rest) == 2 and rest[0] == "completeness":
            return f"your {label} data has {rest[1].replace('_', ' ')} filled in"
        return f"you have {label} data"
    if parts[0] == "domains" and len(parts) == 2:
        return {
            "READY": f"your {parts[1]} data is ready",
            "PARTIAL": f"your {parts[1]} data is partly ready",
        }.get(actual if isinstance(actual, str) else "")
    if parts[0] == "business_signals" and len(parts) == 2:
        return _have_signal(parts[1], op, value, actual)
    return None


def _have_signal(name: str, op: str, value: Any, actual: Any) -> str | None:
    matched = _matched(op, value, actual)
    if name == "revenue_model" and matched:
        return f"you earn through {_join([REVENUE.get(m, m) for m in matched])}"
    if name == "channels" and matched:
        return f"you sell through {_join(matched)}"
    if name == "currencies" and matched:
        return f"you trade in {_join(matched)}"
    if name == "locations" and _is_number(actual):
        return f"you have {_count(actual, 'location')}"
    if name == "b2c_ratio" and _is_number(actual):  # the share now, whichever way the factor asked
        if actual == 0.5:
            return "half of your customers are consumers"
        return f"most of your customers are {'consumers' if actual > 0.5 else 'businesses'}"
    return None


def _have_profile(name: str, op: str, value: Any, actual: Any) -> str | None:
    titles = _titles(name)
    if name == "goals":
        chosen = [titles.get(m, m) for m in _matched(op, value, actual)]
        return (
            f"you chose the goal{'s' if len(chosen) > 1 else ''} {_join(_quoted(chosen))}" if chosen else None
        )
    if name == "channels":
        chosen = [titles.get(m, m).lower() for m in _matched(op, value, actual)]
        return f"you sell through {_join(chosen)}" if chosen else None
    if name == "locations" and _is_number(actual):
        return f"you have {_count(actual, 'location')}"
    if isinstance(actual, str) and actual in titles:
        return f"your {name.replace('_', ' ')} is “{titles[actual]}”"
    return None


def held_tests(condition: Mapping[str, Any], facts: Facts) -> Iterable[Mapping[str, Any]]:
    """The tests that make a holding condition hold (under ``not``, none: an absence explains little)."""
    if "path" in condition:
        if passes(condition, facts):
            yield condition
        return
    for child in condition.get("all", ()):
        yield from held_tests(child, facts)
    for child in condition.get("any", ()):
        yield from held_tests(child, facts)


def reasons(score: Score, facts: Facts, *, positive: bool) -> tuple[str, ...]:
    """Clauses from the factors that held, heaviest first: those that raised the score, or those that lowered it."""
    chosen = [f for f in score.factors if f.held and (f.weight > 0 if positive else f.weight < 0)]
    chosen.sort(key=lambda f: (-abs(f.weight), f.index))
    out: dict[str, None] = {}
    for factor in chosen:
        for test in held_tests(factor.when, facts):
            phrase = have(test, facts)
            if phrase:
                out.setdefault(phrase)
    return tuple(out)[:MAX_REASONS]


# ---------------------------------------------------------------- what a Locked tool needs (gaps)


def _bound(op: str, value: Any, unit: str) -> str | None:
    if not _is_number(value):
        return None
    words = {"gte": "at least", "gt": "more than", "lte": "at most", "lt": "fewer than", "eq": "exactly"}.get(
        op
    )
    return f"{words} {_count(value, unit)}" if words else None


DRP_OWN: Final = frozenset({"drp_version", "generated_at", "tps_version", "cbm_version"})


def wants(path: str, op: str, value: Any) -> str:
    """Words for what a test asks of the data, such as "at least 1 month of invoice data"."""
    parts = path.split(".")
    if path in DRP_OWN and op == "exists":  # every DRP has these: a tenant has one once a dataset loads
        return "a loaded dataset" if value is True else "no loaded dataset"
    if parts[0] == "entities" and len(parts) >= 3:
        label, rest = _entity(parts[1]), parts[2:]
        if (op == "exists" and value is False) or (
            rest == ["present"] and ((op == "eq" and value is False) or (op == "ne" and value is True))
        ):
            return f"no {label} data"
        if op == "exists" or rest == ["present"]:
            return f"{label} data"
        if rest == ["history", "months"] and (bound := _bound(op, value, "month")):
            return f"{bound} of {label} data"
        if rest == ["rows"] and (bound := _bound(op, value, label + " record")):
            return bound
        if rest == ["parties"] and (bound := _bound(op, value, "customer")):
            return f"{label} data covering {bound}"
        if len(rest) == 2 and rest[0] == "completeness" and _is_number(value) and op in ("gte", "gt"):
            return f"{label} data with {rest[1].replace('_', ' ')} filled in on {value * 100:g}% of rows"
        return f"more {label} data"
    if parts[0] == "domains" and len(parts) == 2:
        return f"{parts[1]} data that is ready" if op == "eq" and value == "READY" else f"{parts[1]} data"
    if parts[0] == "business_signals" and len(parts) == 2:
        name = parts[1]
        if name == "revenue_model" and isinstance(value, list) and op in ("contains_any", "contains_all"):
            kinds = [REVENUE_DATA.get(v, f"{v} data") for v in value]
            return _join(kinds, "or" if op == "contains_any" else "and")
        if name == "locations" and (bound := _bound(op, value, "location")):
            return f"{bound} on record"
        if name == "currencies" and isinstance(value, list):
            return f"sales in {_join([str(v) for v in value], 'or' if op == 'contains_any' else 'and')}"
        if name == "channels":
            return "sales channel data"
        if name == "b2c_ratio":
            return "customers typed as businesses or consumers"
    return "more data"


def gap_words(gap: Gap) -> str:
    if not gap.negated:
        return wants(gap.path, gap.op, gap.value)
    if gap.op == "exists" and isinstance(gap.value, bool):
        return wants(gap.path, "exists", not gap.value)
    if gap.op in FLIP:
        return wants(gap.path, FLIP[gap.op], gap.value)
    return "different data"


def lacks(needs: Sequence[Need]) -> tuple[str, ...]:
    """One phrase per need, its alternatives joined with "or"."""
    phrases = []
    for need in needs:
        options = list(dict.fromkeys(gap_words(g) for g in need))
        phrases.append(_join(options, "or"))
    return tuple(dict.fromkeys(phrases))


def requirement_words(condition: Mapping[str, Any], *, negated: bool = False) -> str:
    """What a requirement asks of the data, from the manifest alone (T-03): a test's words, alternatives joined with
    "or", conditions that must all hold with "and"; ``not`` turns each test round."""
    if "path" in condition:
        return gap_words(Gap(condition["path"], condition["op"], condition["value"], negated, None))
    if "not" in condition:
        return requirement_words(condition["not"], negated=not negated)
    for key, word in (("all", "or" if negated else "and"), ("any", "and" if negated else "or")):
        if key in condition:
            parts = [requirement_words(c, negated=negated) for c in condition[key]]
            return _join(list(dict.fromkeys(p for p in parts if p)), word) or "nothing"
    return "more data"


# ---------------------------------------------------------------- the explanation


def explain(
    status: str, score: Score, needs: Sequence[Need], facts: Facts, *, overflow: bool, cap: int
) -> Explanation:
    if status == "locked":
        wanted = lacks(needs)
        shown = list(wanted[:MAX_NEEDS_SHOWN]) + (["more"] if len(wanted) > MAX_NEEDS_SHOWN else [])
        return Explanation(status, f"Locked: it needs {_join(shown)}.", wanted)
    if status == "not_relevant":
        against = reasons(score, facts, positive=False)
        text = (
            f"Not suggested because {_join(list(against))}."
            if against
            else "Not suggested: it is meant for businesses unlike yours."
        )
        return Explanation(status, text, against)
    found = reasons(score, facts, positive=True)
    text = (
        f"Recommended because {_join(list(found))}." if found else "Recommended: your data has what it needs."
    )
    if overflow:
        plan = "includes no primary tools"
        if cap:
            plan = f"includes {_count(cap, 'primary tool')}, and those fit you better"
        return Explanation("secondary_overflow", f"{text} It is an add-on because your plan {plan}.", found)
    return Explanation(status, text, found)
