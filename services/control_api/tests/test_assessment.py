"""Assessment (P3-T5a, ADR-0091): the requirements evaluator, the RuleScorer, statuses, top-K and explanations.

Pure functions: no database. Every DRP here is checked against DRP v1 and every manifest against Tool Manifest v1, so
the tables cannot drift from the contracts.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

import pytest

from control_api.assessment import (
    AssignmentScorer,
    Facts,
    RuleScorer,
    Score,
    Status,
    Thresholds,
    assess,
    core_for,
    holds,
    needs,
)
from control_api.assessment import conditions as cond
from control_api.assessment import explain as ex
from dcs_contracts.drp import drp_errors
from dcs_contracts.tool_manifest import ToolManifest, validate_tool_manifest
from ref_tools import manifest as ref_manifest

DOMAINS = (
    "party",
    "sales",
    "commerce",
    "finance",
    "marketing",
    "web",
    "support",
    "people",
    "operations",
    "communication",
    "generic",
)
ABSENT = {"present": False}


def entity(
    rows: int = 10,
    months: int | None = None,
    parties: int | None = None,
    completeness: dict[str, float] | None = None,
) -> dict[str, Any]:
    history = (
        None
        if months is None
        else {
            "field": "issued_at",
            "first": "2025-01-01",
            "last": "2026-02-28",
            "months": months,
            "gap_months": 0,
        }
    )
    out: dict[str, Any] = {
        "present": True,
        "rows": rows,
        "history": history,
        "completeness": completeness or {},
        "dq_score": None,
        "freshness_hours": None,
        "sources": ["src_a"],
    }
    if parties is not None:
        out["parties"] = parties
    return out


def drp(
    entities: dict[str, Any] | None = None,
    *,
    revenue_model: tuple[str, ...] = (),
    channels: tuple[str, ...] = (),
    locations: int = 0,
    currencies: tuple[str, ...] = ("INR",),
    b2c: float | None = None,
    domains: dict[str, str] | None = None,
) -> dict[str, Any]:
    doc = {
        "drp_version": "1.0",
        "tenant_id": "t_abcdefghij",
        "generated_at": "2026-12-13T10:00:00Z",
        "tps_version": "1.0.0",
        "cbm_version": "1.0",
        "business_signals": {
            "revenue_model": list(revenue_model),
            "b2c_ratio": b2c,
            "locations": locations,
            "currencies": list(currencies),
            "channels": list(channels),
        },
        "entities": entities or {},
        "domains": dict.fromkeys(DOMAINS, "MISSING") | (domains or {}),
    }
    assert drp_errors(doc) == []
    return doc


def when(path: str, op: str, value: Any) -> dict[str, Any]:
    return {"path": path, "op": op, "value": value}


def tool(
    tool_id: str,
    *,
    base: float = 0.5,
    factors: list[dict[str, Any]] | None = None,
    requirements: dict[str, Any] | None = None,
    primary_eligible: bool = True,
    core: list[str] | None = None,
    hints: dict[str, list[str]] | None = None,
) -> ToolManifest:
    doc: dict[str, Any] = copy.deepcopy(dict(ref_manifest("ref.revenue_by_month")))
    doc["id"] = tool_id
    doc["requirements"] = requirements if requirements is not None else {"all": []}
    doc["relevance"] = {
        "base": base,
        "factors": factors or [],
        "core_for_industries": core if core is not None else ["*"],
    }
    doc["tier_hint"] = {"primary_eligible": primary_eligible, "addon_price": None}
    if hints is None:
        doc.pop("unlock_hints", None)
    else:
        doc["unlock_hints"] = hints
    return validate_tool_manifest(doc)


INVOICES = drp({"invoice": entity(rows=1240, months=26, parties=310)}, revenue_model=("subscription",))
FACTS = Facts(INVOICES, {"industry": "retail.kirana", "goals": ["sales_growth"], "channels": ["storefront"]})


# ---------------------------------------------------------------- paths and tests


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("entities.invoice.rows", 1240),
        ("entities.invoice.history.months", 26),
        ("business_signals.revenue_model", ["subscription"]),
        ("profile.industry", "retail.kirana"),
        ("profile.goals", ["sales_growth"]),
        ("entities.payment.rows", cond.MISSING),  # the entity is not in the DRP
        ("entities.invoice.dq_score", cond.MISSING),  # null: not known
        ("business_signals.b2c_ratio", cond.MISSING),
        ("entities.invoice.sources.0", cond.MISSING),  # no indexing into lists
        ("entities.invoice.rows.more", cond.MISSING),
        ("profile.size_band", cond.MISSING),
    ],
)
def test_paths_read_the_drp_or_the_profile(path: str, expected: Any) -> None:
    got = FACTS.get(path)
    assert got is cond.MISSING if expected is cond.MISSING else got == expected


def test_an_absent_entity_has_only_its_flag() -> None:
    facts = Facts(drp({"invoice": ABSENT}), {})
    assert facts.get("entities.invoice.present") is False
    assert facts.get("entities.invoice.history.months") is cond.MISSING


@pytest.mark.parametrize(
    ("op", "path", "value", "expected"),
    [
        ("eq", "entities.invoice.rows", 1240, True),
        ("eq", "entities.invoice.rows", 1240.0, True),  # JSON numbers
        ("eq", "entities.invoice.present", True, True),
        ("eq", "entities.invoice.present", 1, False),  # true is not 1
        ("eq", "entities.invoice.rows", "1240", False),
        ("ne", "entities.invoice.rows", 1, True),
        ("ne", "entities.payment.rows", 1, False),  # missing fails every test but exists: false
        ("gt", "entities.invoice.history.months", 25, True),
        ("gt", "entities.invoice.history.months", 26, False),
        ("gte", "entities.invoice.history.months", 26, True),
        ("lt", "entities.invoice.history.months", 27, True),
        ("lte", "entities.invoice.history.months", 25, False),
        ("gte", "entities.invoice.present", 0, False),  # a boolean is not a number
        ("gte", "profile.industry", 1, False),
        ("gte", "entities.payment.rows", 0, False),
        ("in", "profile.industry", ["retail.kirana", "food.restaurant"], True),
        ("in", "profile.industry", ["food.restaurant"], False),
        ("in", "entities.invoice.present", [1], False),
        ("contains_any", "business_signals.revenue_model", ["project", "subscription"], True),
        ("contains_any", "business_signals.revenue_model", ["project"], False),
        ("contains_all", "business_signals.revenue_model", ["subscription"], True),
        ("contains_all", "business_signals.revenue_model", ["subscription", "project"], False),
        ("contains_any", "profile.industry", ["retail.kirana"], False),  # not a list
        ("contains_any", "business_signals.revenue_model", [], False),
        ("exists", "entities.invoice.rows", True, True),
        ("exists", "entities.invoice.rows", False, False),
        ("exists", "entities.payment.rows", False, True),
        ("exists", "entities.invoice.dq_score", True, False),  # null is not known
        ("exists", "entities.invoice.dq_score", False, True),
        ("exists", "entities.invoice.rows", "yes", False),
        ("matches", "entities.invoice.rows", 1, False),  # an operator the registry would refuse
        ("eq", "business_signals.revenue_model", ["subscription"], True),
        ("eq", "business_signals.revenue_model", ["project"], False),
        ("eq", "business_signals.revenue_model", [True], False),
        ("eq", "entities.invoice.completeness", {}, True),
        ("eq", "entities.invoice.completeness", {"total_minor": 1}, False),
    ],
)
def test_operators(op: str, path: str, value: Any, expected: bool) -> None:
    assert cond.passes(when(path, op, value), FACTS) is expected


HAS = when("entities.invoice.rows", "gte", 1)  # holds
LONG = when("entities.invoice.history.months", "gte", 36)  # fails
PAY = when("entities.payment.history.months", "gte", 1)  # fails: no payments
SUB = when("business_signals.revenue_model", "contains_any", ["subscription"])  # holds


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ({"all": []}, True),
        ({"all": [HAS, SUB]}, True),
        ({"all": [HAS, LONG]}, False),
        ({"any": [LONG, PAY]}, False),
        ({"any": [LONG, HAS]}, True),
        ({"not": LONG}, True),
        ({"not": {"all": [HAS, SUB]}}, False),
        ({"any": [{"not": HAS}, {"all": [SUB, {"not": PAY}]}]}, True),
        ({}, False),
    ],
)
def test_combinators(condition: dict[str, Any], expected: bool) -> None:
    assert holds(condition, FACTS) is expected


def shape(lacking: tuple[cond.Need, ...]) -> list[list[tuple[str, bool]]]:
    """Needs as (path, negated) lists, to compare with a table."""
    return [[(g.path, g.negated) for g in need] for need in lacking]


L, P = "entities.invoice.history.months", "entities.payment.history.months"
H, S = "entities.invoice.rows", "business_signals.revenue_model"
Q = when("entities.quote.rows", "gte", 1)  # fails: no quotes


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ({"all": [HAS, SUB]}, []),  # holds: needs nothing
        (LONG, [[(L, False)]]),
        ({"all": [HAS, LONG, PAY]}, [[(L, False)], [(P, False)]]),  # both, separately
        ({"any": [LONG, PAY]}, [[(L, False), (P, False)]]),  # either
        ({"all": [{"any": [LONG, PAY]}, Q]}, [[(L, False), (P, False)], [("entities.quote.rows", False)]]),
        (
            {"any": [{"all": [LONG, PAY]}, Q]},
            [[(L, False), ("entities.quote.rows", False)], [(P, False), ("entities.quote.rows", False)]],
        ),
        ({"not": HAS}, [[(H, True)]]),  # it must stop holding
        ({"not": {"any": [HAS, PAY]}}, [[(H, True)]]),  # only what holds needs breaking
        ({"not": {"all": [HAS, SUB]}}, [[(H, True), (S, True)]]),  # breaking either is enough
        ({"not": {"not": LONG}}, [[(L, False)]]),
        ({"any": [LONG, {"all": [LONG, PAY]}]}, [[(L, False)]]),  # (L) implies (L or P): the longer need goes
        ({"all": [LONG, LONG]}, [[(L, False)]]),  # no repeats
    ],
)
def test_needs_say_what_is_lacking(condition: dict[str, Any], expected: list[list[tuple[str, bool]]]) -> None:
    assert shape(needs(condition, FACTS)) == expected


def test_a_gap_carries_the_value_now() -> None:
    (need,) = needs({"all": [LONG]}, FACTS)
    assert need[0].actual == 26
    (need,) = needs({"all": [PAY]}, FACTS)
    assert need[0].actual is None


def test_too_many_alternatives_fold_into_one_need() -> None:
    def failing(i: int) -> dict[str, Any]:
        return when(f"entities.invoice.completeness.f{i}", "gte", 0.5)

    left = {"all": [failing(i) for i in range(10)]}
    right = {"all": [failing(i) for i in range(10, 20)]}
    (need,) = needs({"any": [left, right]}, FACTS)  # 100 needs distributed: folded
    assert len(need) == 20


def test_a_not_that_cannot_be_broken_needs_nothing_it_can_name() -> None:
    assert needs({"not": {"all": []}}, FACTS) == ()
    assert needs({}, FACTS) == ()  # a node of no known kind fails and names nothing
    assert needs({"not": {}}, FACTS) == ()  # ...so its negation holds
    gap = cond.Gap("entities.x.rows", "gte", 1, False, None)
    assert cond._tidy([(), (gap, gap)]) == [(gap,)]
    assert repr(cond.MISSING) == "MISSING"


# ---------------------------------------------------------------- the RuleScorer


def factor(when: dict[str, Any], weight: float) -> dict[str, Any]:
    return {"when": when, "weight": weight}


@pytest.mark.parametrize(
    ("base", "factors", "expected"),
    [
        (0.5, [], 0.5),
        (0.5, [factor(SUB, 0.3), factor(LONG, 0.4)], 0.8),  # only what holds counts
        (0.4, [factor(SUB, 0.3)], 0.7),  # sums are rounded to six places, so 0.4 + 0.3 meets τ_primary
        (0.5, [factor(SUB, 0.3), factor(HAS, 0.3)], 1.0),  # clamped
        (0.2, [factor(SUB, -0.5)], 0.0),
        (0.5, [factor(when("profile.goals", "contains_any", ["sales_growth"]), 0.1)], 0.6),  # profile factors
    ],
)
def test_rule_scorer(base: float, factors: list[dict[str, Any]], expected: float) -> None:
    score = RuleScorer().score(tool("t.x", base=base, factors=factors), FACTS.profile, FACTS.drp)
    assert score.value == expected
    assert [f.held for f in score.factors] == [holds(f["when"], FACTS) for f in factors]
    assert RuleScorer().name == "rule@1"


@pytest.mark.parametrize(
    ("codes", "industry", "expected"),
    [
        (["*"], None, True),
        (["*"], "other", True),
        (["retail.kirana"], "retail.kirana", True),
        (["retail.*"], "retail.apparel", True),
        (["retail.*"], "food.restaurant", False),
        (["food.restaurant"], "retail.kirana", False),
        ([], "retail.kirana", False),
        (["retail.*"], None, False),
        (["retail.*"], "other", False),
        (["retail.*"], 7, False),
    ],
)
def test_core_for(codes: list[str], industry: Any, expected: bool) -> None:
    assert core_for(tool("t.x", core=codes), industry) is expected


@pytest.mark.parametrize(("relevant", "primary"), [(0.8, 0.7), (-0.1, 0.5), (0.3, 1.1)])
def test_thresholds_are_ordered_shares(relevant: float, primary: float) -> None:
    with pytest.raises(ValueError, match="thresholds"):
        Thresholds(relevant, primary)


# ---------------------------------------------------------------- statuses


def run(
    tools: list[ToolManifest],
    the_drp: Mapping[str, Any] = INVOICES,
    profile: Mapping[str, Any] | None = None,
    *,
    cap: int = 5,
    scorer: AssignmentScorer | None = None,
) -> dict[str, Any]:
    out = assess(
        tools,
        FACTS.profile if profile is None else profile,
        the_drp,
        scorer=scorer or RuleScorer(),
        thresholds=Thresholds(),
        primary_cap=cap,
    )
    return {a.tool_id: a for a in out}


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"base": 0.8}, Status.PRIMARY),
        ({"base": 0.7}, Status.PRIMARY),  # τ_primary itself
        ({"base": 0.69}, Status.SECONDARY),
        ({"base": 0.35}, Status.SECONDARY),  # τ_relevant itself
        ({"base": 0.34}, Status.NOT_RELEVANT),
        ({"base": 0.9, "primary_eligible": False}, Status.SECONDARY),
        ({"base": 0.9, "core": ["food.*"]}, Status.SECONDARY),  # not core for a kirana
        ({"base": 0.9, "core": ["retail.*"]}, Status.PRIMARY),
        ({"base": 0.9, "requirements": {"all": [LONG]}}, Status.LOCKED),
        ({"base": 0.2, "requirements": {"all": [LONG]}}, Status.NOT_RELEVANT),  # relevance first: no hints
        ({"base": 0.3, "factors": [factor(SUB, 0.5)]}, Status.PRIMARY),
    ],
)
def test_status(kwargs: dict[str, Any], status: Status) -> None:
    (a,) = run([tool("t.x", **kwargs)]).values()
    assert a.status is status
    assert a.overflow is False
    assert a.eligible is ("requirements" not in kwargs)
    assert bool(a.unlock_hints) is (status is Status.LOCKED)


def test_primary_is_the_top_k_by_relevance_then_id() -> None:
    tools = [tool("t.c", base=0.9), tool("t.a", base=0.8), tool("t.b", base=0.8), tool("t.d", base=0.75)]
    got = run(tools, cap=2)
    assert {k: (a.status.value, a.overflow) for k, a in got.items()} == {
        "t.c": ("primary", False),
        "t.a": ("primary", False),  # ties go by tool ID
        "t.b": ("secondary", True),
        "t.d": ("secondary", True),
    }
    assert list(got) == ["t.c", "t.a", "t.b", "t.d"]
    assert all(a.status is Status.SECONDARY for a in run(tools, cap=0).values())


def test_the_order_is_status_then_relevance_then_id() -> None:
    tools = [
        tool("t.not", base=0.1),
        tool("t.locked", base=0.9, requirements={"all": [PAY]}),
        tool("t.second", base=0.5),
        tool("t.first", base=0.9),
        tool("t.second2", base=0.6),
    ]
    order = [
        a.tool_id
        for a in assess(tools, {}, INVOICES, scorer=RuleScorer(), thresholds=Thresholds(), primary_cap=5)
    ]
    assert order == ["t.first", "t.second2", "t.second", "t.locked", "t.not"]


def test_one_manifest_per_tool_and_a_cap_of_zero_or_more() -> None:
    with pytest.raises(ValueError, match="one manifest"):
        run([tool("t.x"), tool("t.x")])
    with pytest.raises(ValueError, match="primary_cap"):
        run([tool("t.x")], cap=-1)


def test_any_scorer_plugs_in() -> None:
    class Constant:
        name = "constant@test"

        def score(self, tool: ToolManifest, profile: Mapping[str, Any], drp: Mapping[str, Any]) -> Score:
            return Score(0.9)

    (a,) = run([tool("t.x", base=0.0)], scorer=Constant()).values()
    assert a.status is Status.PRIMARY
    assert a.explanation.text == "Recommended: your data has what it needs."


def test_unlock_hints_name_the_connectors_for_each_need() -> None:
    requirements = {"all": [{"any": [LONG, PAY]}, Q, {"not": HAS}]}
    hints = {
        L: ["zoho_books", "tally_prime"],
        P: ["razorpay", "zoho_books"],
        "entities.invoice.rows": ["never"],
    }
    (a,) = run([tool("t.x", base=0.9, requirements=requirements, hints=hints)]).values()
    assert [(shape((h.gaps,))[0], h.connectors) for h in a.unlock_hints] == [
        ([(L, False), (P, False)], ("zoho_books", "tally_prime", "razorpay")),
        ([("entities.quote.rows", False)], ()),  # no connector named for it
        ([(H, True)], ()),  # connecting data never makes a test stop holding
    ]


def test_each_top_level_requirement_is_recorded_held_or_not() -> None:
    """T-03 marks each requirement held or not (P3-T9b1): the root ``all``'s conditions, or the root alone."""
    many = {"all": [HAS, {"any": [LONG, PAY]}, {"not": Q}]}
    tools = [
        tool("t.many", base=0.9, requirements=many),
        tool("t.one", base=0.9, requirements=PAY),
        tool("t.none", base=0.9),
    ]
    got = {k: a.requirements for k, a in run(tools).items()}
    assert got == {"t.many": (True, False, True), "t.one": (False,), "t.none": ()}
    assert cond.top_level(many) == many["all"]
    assert cond.top_level({"any": [HAS]}) == [{"any": [HAS]}]
    assert cond.top_level({"all": []}) == []


@pytest.mark.parametrize(
    ("condition", "words"),
    [
        (HAS, "at least 1 invoice record"),
        ({"not": HAS}, "fewer than 1 invoice record"),
        ({"any": [LONG, PAY]}, "at least 36 months of invoice data or at least 1 month of payment data"),
        ({"all": [HAS, SUB]}, "at least 1 invoice record and subscription or membership data"),
        ({"not": {"any": [HAS, PAY]}}, "fewer than 1 invoice record and fewer than 1 month of payment data"),
        ({"not": {"all": [HAS, PAY]}}, "fewer than 1 invoice record or fewer than 1 month of payment data"),
        ({"not": {"not": Q}}, "at least 1 quote record"),
        ({"any": [HAS, HAS]}, "at least 1 invoice record"),  # said once
        ({"all": []}, "nothing"),
        ({}, "more data"),
    ],
)
def test_a_requirement_in_words(condition: dict[str, Any], words: str) -> None:
    assert ex.requirement_words(condition) == words


# ---------------------------------------------------------------- the reference tools


NORTHWIND = drp(
    {
        "payment": entity(rows=4200, months=14, parties=380),
        "membership": entity(rows=400, months=14),
        "invoice": ABSENT,
    },
    revenue_model=("subscription", "transactional"),
)


def test_revenue_by_month_for_a_gym_with_payments_only() -> None:
    profile = {"industry": "wellness.gym", "goals": ["sales_growth", "customer_retention"]}
    got = run([ref_manifest("ref.revenue_by_month"), ref_manifest("ref.echo")], NORTHWIND, profile)
    revenue = got["ref.revenue_by_month"]
    assert (revenue.status, revenue.relevance.value) == (Status.PRIMARY, 0.9)
    assert revenue.explanation.text == (
        "Recommended because you earn through one-off sales and subscriptions and you chose the goal “Grow sales”."
    )
    echo = got["ref.echo"]
    assert echo.status is Status.NOT_RELEVANT
    assert echo.explanation.text == "Not suggested: it is meant for businesses unlike yours."


def test_revenue_by_month_is_locked_without_invoices_or_payments() -> None:
    (a,) = run(
        [ref_manifest("ref.revenue_by_month")], drp({"party": entity()}), {"industry": "retail.kirana"}
    ).values()
    assert a.status is Status.LOCKED
    assert a.relevance.value == 0.5
    assert (
        a.explanation.text
        == "Locked: it needs at least 1 month of invoice data or at least 1 month of payment data."
    )
    (hint,) = a.unlock_hints
    assert hint.connectors == ("zoho_books", "tally_prime", "quickbooks_online", "razorpay")


# ---------------------------------------------------------------- explanations


@pytest.mark.parametrize(
    ("t", "phrase"),
    [
        (when("entities.invoice.history.months", "gte", 12), "you have 26 months of invoice data"),
        (when("entities.invoice.rows", "gte", 1), "you have 1,240 invoice records"),
        (when("entities.invoice.parties", "gte", 100), "your invoice data covers 310 customers"),
        (when("entities.invoice.present", "eq", True), "you have invoice data"),
        (
            when("entities.invoice.completeness.total_minor", "gte", 0.9),
            "your invoice data has total minor filled in",
        ),
        (when("entities.invoice.freshness_hours", "exists", False), None),  # missing: nothing to say
        (when("entities.order_line.sources", "exists", True), "you have order line data"),
        (when("domains.finance", "eq", "READY"), "your finance data is ready"),
        (when("domains.sales", "in", ["PARTIAL"]), "your sales data is partly ready"),
        (when("domains.web", "eq", "MISSING"), None),
        (
            when("business_signals.revenue_model", "contains_any", ["subscription", "project"]),
            "you earn through subscriptions",
        ),
        (when("business_signals.channels", "contains_any", ["online", "pos"]), "you sell through online"),
        (when("business_signals.currencies", "contains_all", ["INR"]), "you trade in INR"),
        (when("business_signals.locations", "gte", 2), "you have 3 locations"),
        (when("business_signals.b2c_ratio", "gte", 0.5), "most of your customers are consumers"),
        (when("business_signals.b2c_ratio", "lt", 0.9), "most of your customers are consumers"),
        (when("business_signals.b2c_ratio", "exists", True), "most of your customers are consumers"),
        (when("business_signals.currencies", "contains_any", ["USD"]), None),  # nothing matched
        (
            when("profile.goals", "contains_any", ["sales_growth", "cash_flow"]),
            "you chose the goals “Grow sales” and “Know my cash position and collect faster”",
        ),
        (when("profile.channels", "contains_any", ["storefront"]), "you sell through own shop or outlet"),
        (when("profile.industry", "eq", "retail.kirana"), "your industry is “Kirana and general store”"),
        (when("profile.size_band", "eq", "1-10"), "your size band is “1 to 10 people”"),
        (when("profile.locations", "gte", 1), "you have 1 location"),
        (when("profile.timezone", "exists", True), None),
        (when("tps_version", "exists", True), None),
    ],
)
def test_have_phrases(t: dict[str, Any], phrase: str | None) -> None:
    facts = Facts(
        drp(
            {
                "invoice": entity(rows=1240, months=26, parties=310, completeness={"total_minor": 0.95}),
                "order_line": entity(),
            },
            revenue_model=("subscription",),
            channels=("online", "a-shop-name"),
            locations=3,
            b2c=0.8,
            domains={"finance": "READY", "sales": "PARTIAL"},
        ),
        {
            "industry": "retail.kirana",
            "goals": ["sales_growth", "cash_flow"],
            "channels": ["storefront"],
            "size_band": "1-10",
            "locations": 1,
            "timezone": "Asia/Kolkata",
        },
    )
    assert ex.have(t, facts) == phrase


def test_explanations_never_repeat_the_tenants_values() -> None:
    """Only the manifest's values that matched are named: a channel the tenant typed stays out."""
    the_drp = drp({"invoice": entity()}, channels=("Rahul's stall", "online"))
    (a,) = run(
        [
            tool(
                "t.x",
                base=0.5,
                factors=[factor(when("business_signals.channels", "contains_any", ["online"]), 0.3)],
            )
        ],
        the_drp,
    ).values()
    assert "Rahul" not in a.explanation.text
    assert a.explanation.text == "Recommended because you sell through online."


@pytest.mark.parametrize(
    ("path", "op", "value", "words"),
    [
        ("entities.invoice.history.months", "gte", 1, "at least 1 month of invoice data"),
        ("entities.invoice.history.months", "gt", 11, "more than 11 months of invoice data"),
        ("entities.invoice.history.months", "lt", 3, "fewer than 3 months of invoice data"),
        ("entities.invoice.history.months", "in", [1], "more invoice data"),
        ("entities.ad_performance_daily.rows", "gte", 30, "at least 30 daily ad performance records"),
        ("entities.invoice.parties", "gte", 1000, "invoice data covering at least 1,000 customers"),
        (
            "entities.invoice.completeness.total_minor",
            "gte",
            0.9,
            "invoice data with total minor filled in on 90% of rows",
        ),
        ("entities.invoice.present", "eq", True, "invoice data"),
        ("entities.invoice.rows", "exists", True, "invoice data"),
        ("entities.invoice.present", "eq", False, "no invoice data"),
        ("entities.invoice.rows", "exists", False, "no invoice data"),
        ("entities.no_such_table.rows", "gte", 1, "at least 1 no such table record"),
        ("domains.finance", "eq", "READY", "finance data that is ready"),
        ("domains.finance", "in", ["READY", "PARTIAL"], "finance data"),
        (
            "business_signals.revenue_model",
            "contains_any",
            ["subscription", "project"],
            "subscription or membership data or quote data",
        ),
        (
            "business_signals.revenue_model",
            "contains_all",
            ["transactional"],
            "order, invoice or payment data",
        ),
        ("business_signals.locations", "gte", 2, "at least 2 locations on record"),
        ("business_signals.currencies", "contains_any", ["INR", "USD"], "sales in INR or USD"),
        ("business_signals.channels", "contains_any", ["online"], "sales channel data"),
        ("business_signals.b2c_ratio", "gte", 0.5, "customers typed as businesses or consumers"),
        ("business_signals.revenue_model", "eq", "subscription", "more data"),
        ("generated_at", "exists", True, "a loaded dataset"),  # every DRP has it (ref.data_health)
        ("tps_version", "exists", False, "no loaded dataset"),
        ("tps_version", "eq", "0.1.0", "more data"),
        ("tenant_id", "exists", True, "more data"),
    ],
)
def test_what_a_locked_tool_wants(path: str, op: str, value: Any, words: str) -> None:
    assert ex.wants(path, op, value) == words


@pytest.mark.parametrize(
    ("condition", "words"),
    [
        ({"not": when("entities.invoice.history.months", "gte", 12)}, "fewer than 12 months of invoice data"),
        ({"not": when("entities.invoice.rows", "exists", True)}, "no invoice data"),
        ({"not": when("entities.invoice.present", "eq", True)}, "no invoice data"),
        ({"not": when("profile.industry", "in", ["retail.kirana"])}, "different data"),
    ],
)
def test_a_negated_gap_is_said_the_other_way_round(condition: dict[str, Any], words: str) -> None:
    ((gap,),) = needs(condition, FACTS)
    assert ex.gap_words(gap) == words


def test_reasons_are_the_heaviest_three_and_a_not_relevant_tool_says_why() -> None:
    factors = [
        factor(when("entities.invoice.present", "eq", True), 0.05),
        factor(SUB, 0.3),
        factor(when("entities.invoice.history.months", "gte", 12), 0.2),
        factor(when("entities.invoice.parties", "gte", 100), 0.1),
        factor(LONG, 0.4),  # does not hold
    ]
    (a,) = run([tool("t.x", base=0.3, factors=factors)]).values()
    assert a.explanation.reasons == (
        "you earn through subscriptions",
        "you have 26 months of invoice data",
        "your invoice data covers 310 customers",
    )
    against = [factor(SUB, -0.4), factor(HAS, 0.1)]
    (b,) = run([tool("t.y", base=0.5, factors=against)]).values()
    assert (b.status, b.explanation.text) == (
        Status.NOT_RELEVANT,
        "Not suggested because you earn through subscriptions.",
    )


def test_an_overflowing_tool_says_it_is_an_add_on() -> None:
    got = run([tool("t.a", base=0.9), tool("t.b", base=0.8)], cap=1)
    assert got["t.b"].explanation.code == "secondary_overflow"
    assert got["t.b"].explanation.text == (
        "Recommended: your data has what it needs. It is an add-on because your plan includes 1 primary tool, and "
        "those fit you better."
    )
    (only,) = run([tool("t.a", base=0.9)], cap=0).values()
    assert only.explanation.text.endswith("It is an add-on because your plan includes no primary tools.")


def test_a_locked_tool_shows_three_needs_and_says_there_are_more() -> None:
    requirements = {
        "all": [when(f"entities.{e}.rows", "gte", 1) for e in ("quote", "order", "refund", "bill")]
    }
    (a,) = run([tool("t.x", base=0.9, requirements=requirements)]).values()
    assert a.explanation.text == (
        "Locked: it needs at least 1 quote record, at least 1 order record, at least 1 refund record and more."
    )
    assert len(a.explanation.reasons) == 4


def test_numbers_read_as_people_write_them() -> None:
    assert [ex._n(v) for v in (1240, 26.0, 2.5, 1234567.125)] == ["1,240", "26", "2.5", "1,234,567.12"]
    assert [ex._count(v, "month") for v in (1, 2, 1.0)] == ["1 month", "2 months", "1 month"]
    assert ex._join([]) == "" and ex._join(["a"]) == "a" and ex._join(["a", "b", "c"], "or") == "a, b or c"


@pytest.mark.parametrize(
    ("share", "phrase"),
    [(0.5, "half of your customers are consumers"), (0.2, "most of your customers are businesses")],
)
def test_the_b2c_phrase_follows_the_share(share: float, phrase: str) -> None:
    facts = Facts(drp(b2c=share), {})
    assert ex.have(when("business_signals.b2c_ratio", "gte", 0.0), facts) == phrase


def test_a_factor_built_from_all_and_any_explains_with_the_tests_that_held() -> None:
    factors = [factor({"any": [LONG, SUB]}, 0.3), factor({"all": [HAS, {"not": PAY}]}, 0.2)]
    (a,) = run([tool("t.x", base=0.3, factors=factors)]).values()
    assert a.explanation.reasons == ("you earn through subscriptions", "you have 1,240 invoice records")
