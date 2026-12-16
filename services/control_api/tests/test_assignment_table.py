"""Assignment, table-driven (SPEC §13 Phase 3, P3-T15): whole (Business Profile, DRP) fixtures over the reference
catalog → its Primary / Secondary / Locked / Not relevant sets; cap overflow → Secondary; each Locked tool's unlock
hints: the gaps to close, the value each path has now and the connectors that can close them.

The catalog is the reference tools' manifests as released, the thresholds and the cap are the panel's defaults and
every fixture is checked against its contract (Business Profile v1, DRP v1), so a change to a manifest, a default or
the rules shows up here as a changed set. The rules themselves are tested one by one in ``test_assessment.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from control_api.assessment import RuleScorer, Status, Thresholds, ToolAssessment, assess
from control_api.config.catalog import SETTINGS_BY_KEY
from dcs_contracts.business_profile import profile_errors
from dcs_contracts.drp import drp_errors
from ref_tools import manifest, tool_ids

CATALOG = [manifest(t) for t in tool_ids()]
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
ABSENT: dict[str, Any] = {"present": False}

# What every business gets from the reference catalog, whatever its data: two add-ons (never primary-eligible, no
# requirement a DRP lacks) and four tools no business is offered (relevance below τ_relevant).
ADD_ONS = frozenset({"ref.action", "ref.data_health"})
NEVER = frozenset({"ref.echo", "ref.fail", "ref.insufficient", "ref.slow"})

# The connectors each reference manifest names for the paths it needs.
PARTY_CONNECTORS = ("hubspot", "zoho_crm", "razorpay", "shopify")
REVENUE_CONNECTORS = ("zoho_books", "tally_prime", "quickbooks_online", "razorpay")
PRODUCT_CONNECTORS = ("shopify", "woocommerce", "petpooja", "square_pos", "loyverse")


def default(key: str) -> Any:
    return SETTINGS_BY_KEY[key].default


def thresholds() -> Thresholds:
    """As the assessment reads the panel (``toolkit.settings``), at a fresh deployment's values."""
    relevant = default("engine_bay.relevant_percent") / 100
    return Thresholds(relevant, max(default("engine_bay.primary_percent") / 100, relevant))


def entity(rows: int, months: int | None = None, parties: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "present": True,
        "rows": rows,
        "history": None
        if months is None
        else {
            "field": "occurred_at",
            "first": "2025-01-01",
            "last": "2026-11-30",
            "months": months,
            "gap_months": 0,
        },
        "completeness": {},
        "dq_score": None,
        "freshness_hours": None,
        "sources": ["src_a"],
    }
    if parties is not None:
        out["parties"] = parties
    return out


def drp(entities: dict[str, Any], *revenue_model: str, channels: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "drp_version": "1.0",
        "tenant_id": "t_abcdefghij",
        "generated_at": "2026-12-17T10:00:00Z",
        "tps_version": "1.0.0",
        "cbm_version": "1.0",
        "business_signals": {
            "revenue_model": list(revenue_model),
            "b2c_ratio": None,
            "locations": 1,
            "currencies": ["INR"],
            "channels": list(channels),
        },
        "entities": entities,
        "domains": dict.fromkeys(DOMAINS, "MISSING"),
    }


Hint = tuple[tuple[tuple[str, Any], ...], tuple[str, ...]]  # ((path, value now) per gap, connectors)


@dataclass(frozen=True)
class Case:
    profile: dict[str, Any]
    drp: dict[str, Any]
    primary: frozenset[str]
    secondary: frozenset[str]  # beside the add-ons
    locked: dict[str, tuple[str, list[Hint]]] = field(default_factory=dict)  # the words and the hints


KIRANA = Case(
    {"industry": "retail.kirana", "business_model": "product_sales", "goals": ["sales_growth"]},
    drp(
        {
            "party": entity(300, months=26),
            "invoice": entity(1240, months=26, parties=300),
            "order_line": entity(5200, months=26),
        },
        "transactional",
        channels=("storefront",),
    ),
    primary=frozenset({"ref.customer_count", "ref.revenue_by_month", "ref.top_products"}),
    secondary=frozenset(),
)

CASES: dict[str, Case] = {
    # Everything connected: the three tools its data unlocks are core for a shop, and each reaches τ_primary.
    "a kirana with invoices and order lines": KIRANA,
    # Northwind Fitness: payments, not invoices, carry its revenue; it sells no products.
    "a gym with payments and memberships": Case(
        {
            "industry": "wellness.gym",
            "business_model": "subscription",
            "goals": ["sales_growth", "customer_retention"],
        },
        drp(
            {
                "party": entity(380, months=14),
                "payment": entity(4200, months=14, parties=380),
                "membership": entity(400, months=14),
                "invoice": ABSENT,
            },
            "subscription",
            "transactional",
        ),
        primary=frozenset({"ref.customer_count", "ref.revenue_by_month"}),
        secondary=frozenset(),
        locked={
            "ref.top_products": (
                "Locked: it needs at least 100 order line records.",
                [((("entities.order_line.rows", None),), PRODUCT_CONNECTORS)],
            )
        },
    ),
    # Signed up, nothing connected yet: every tool that would be relevant waits for data, and says which.
    "a consultancy with nothing connected": Case(
        {"industry": "services.consulting", "business_model": "services", "goals": ["reporting"]},
        drp({}, "project"),
        primary=frozenset(),
        secondary=frozenset(),
        locked={
            "ref.customer_count": (
                "Locked: it needs at least 10 party records.",
                [((("entities.party.rows", None),), PARTY_CONNECTORS)],
            ),
            # one need, met by either source: invoices or payments
            "ref.revenue_by_month": (
                "Locked: it needs at least 1 month of invoice data or at least 1 month of payment data.",
                [
                    (
                        (
                            ("entities.invoice.history.months", None),
                            ("entities.payment.history.months", None),
                        ),
                        REVENUE_CONNECTORS,
                    )
                ],
            ),
            "ref.top_products": (
                "Locked: it needs at least 100 order line records.",
                [((("entities.order_line.rows", None),), PRODUCT_CONNECTORS)],
            ),
        },
    ),
    # Too few customers so far: the hint carries the count it has now.
    "a restaurant with eight customers": Case(
        {"industry": "food.restaurant", "business_model": "product_sales", "goals": ["profitability"]},
        drp(
            {"order_line": entity(800, months=3), "payment": entity(900, months=3), "party": entity(8)},
            "transactional",
        ),
        primary=frozenset({"ref.revenue_by_month", "ref.top_products"}),
        secondary=frozenset(),
        locked={
            "ref.customer_count": (
                "Locked: it needs at least 10 party records.",
                [((("entities.party.rows", 8),), PARTY_CONNECTORS)],
            )
        },
    ),
    # A salon that sells products: top products reaches τ_primary but is core for shops, food and trade only, and
    # customer count is unlocked but below τ_primary; both are add-ons, neither because of the cap.
    "a salon selling products": Case(
        {"industry": "wellness.salon", "business_model": "appointments", "goals": ["inventory"]},
        drp(
            {"order_line": entity(300), "party": entity(150, months=8), "payment": entity(600, months=8)},
            "transactional",
        ),
        primary=frozenset({"ref.revenue_by_month"}),
        secondary=frozenset({"ref.customer_count", "ref.top_products"}),
    ),
    # Onboarding skipped: no industry, so only the tools core for every business can be primary.
    "a business without a profile": Case(
        {},
        KIRANA.drp,
        primary=frozenset({"ref.revenue_by_month"}),
        secondary=frozenset({"ref.customer_count", "ref.top_products"}),
    ),
}


def run(case: Case, cap: int | None = None) -> dict[str, ToolAssessment]:
    assert profile_errors(case.profile) == []
    assert drp_errors(case.drp) == []
    got = assess(
        CATALOG,
        case.profile,
        case.drp,
        scorer=RuleScorer(),
        thresholds=thresholds(),
        primary_cap=default("engine_bay.primary_tool_cap") if cap is None else cap,
    )
    return {a.tool_id: a for a in got}


def having(got: dict[str, ToolAssessment], status: Status) -> frozenset[str]:
    return frozenset(t for t, a in got.items() if a.status is status)


def hints(a: ToolAssessment) -> list[Hint]:
    return [(tuple((g.path, g.actual) for g in h.gaps), h.connectors) for h in a.unlock_hints]


def test_the_table_covers_the_whole_catalog() -> None:
    assert {m["id"] for m in CATALOG} == {
        "ref.customer_count",
        "ref.revenue_by_month",
        "ref.top_products",
        *ADD_ONS,
        *NEVER,
    }
    assert default("engine_bay.primary_tool_cap") >= 3  # every case below fits the default plan


@pytest.mark.parametrize("name", list(CASES))
def test_expected_sets(name: str) -> None:
    case = CASES[name]
    got = run(case)
    assert having(got, Status.PRIMARY) == case.primary
    assert having(got, Status.SECONDARY) == case.secondary | ADD_ONS
    assert having(got, Status.LOCKED) == set(case.locked)
    assert having(got, Status.NOT_RELEVANT) == NEVER
    assert not any(a.overflow for a in got.values())  # below the default cap, nothing is moved by it


@pytest.mark.parametrize("name", [n for n, c in CASES.items() if c.locked])
def test_unlock_hints(name: str) -> None:
    case = CASES[name]
    got = run(case)
    for tool_id, (words, expected) in case.locked.items():
        a = got[tool_id]
        assert (a.eligible, a.explanation.text) == (False, words), tool_id
        assert hints(a) == expected, tool_id
    for a in got.values():  # only a Locked tool has hints
        assert bool(a.unlock_hints) is (a.status is Status.LOCKED), a.tool_id


@pytest.mark.parametrize(
    ("cap", "primary", "overflow", "plan"),
    [
        (5, {"ref.revenue_by_month", "ref.customer_count", "ref.top_products"}, set(), ""),
        # customer count and top products tie at 0.7: the tool ID decides
        (
            2,
            {"ref.revenue_by_month", "ref.customer_count"},
            {"ref.top_products"},
            "includes 2 primary tools, and those fit you better",
        ),
        (
            1,
            {"ref.revenue_by_month"},
            {"ref.customer_count", "ref.top_products"},
            "includes 1 primary tool, and those fit you better",
        ),
        (
            0,
            set(),
            {"ref.revenue_by_month", "ref.customer_count", "ref.top_products"},
            "includes no primary tools",
        ),
    ],
)
def test_cap_overflow_is_secondary(cap: int, primary: set[str], overflow: set[str], plan: str) -> None:
    got = run(KIRANA, cap)
    assert having(got, Status.PRIMARY) == primary
    assert having(got, Status.SECONDARY) == overflow | ADD_ONS
    assert {t for t, a in got.items() if a.overflow} == overflow
    for tool_id in overflow:
        a = got[tool_id]
        assert a.eligible and a.core
        assert a.explanation.code == "secondary_overflow"
        assert a.explanation.text.endswith(f"It is an add-on because your plan {plan}.")
    for tool_id in ADD_ONS:  # an add-on by its manifest, not by the cap
        assert (got[tool_id].overflow, got[tool_id].explanation.code) == (False, "secondary")


def test_the_cap_moves_only_primary_candidates() -> None:
    """A tool that is Secondary for its own reasons stays so, and is not counted against the cap."""
    salon = CASES["a salon selling products"]
    for cap in (0, 1, 5):
        got = run(salon, cap)
        assert having(got, Status.SECONDARY) >= salon.secondary | ADD_ONS
        # its one candidate fits a cap of 1; only a cap of 0 moves it
        assert {t for t, a in got.items() if a.overflow} == ({"ref.revenue_by_month"} if cap == 0 else set())
