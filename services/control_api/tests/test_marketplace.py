"""The marketplace's tools on a real Control DB (P3-T9b1, ADR-0096): each tool at the version the assessment reads,
search and categories, one tool with its requirements in words, and each requirement recorded held or not in the
organisation's recommendation."""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest

from control_api import oci_testing as ot
from control_api import toolkit
from control_api.registry import RegistryActivities
from control_api.testing import publish, seed_drp
from dcs_contracts.workflows import AssessInput
from ref_tools import manifest as ref_manifest

pytestmark = pytest.mark.integration

PRICE = {"amount_minor": 49900, "currency": "INR", "period": "month"}
NEEDS = {
    "all": [
        {"path": "entities.invoice.present", "op": "eq", "value": True},
        {"path": "entities.invoice.history.months", "op": "gte", "value": 1},
        {"path": "entities.invoice.completeness.total_minor", "op": "gte", "value": 0.9},
    ]
}
INVOICES: dict[str, Any] = {
    "invoice": {
        "present": True,
        "rows": 40,
        "history": {
            "field": "issue_date",
            "first": "2026-01-01",
            "last": "2026-06-30",
            "months": 6,
            "gap_months": 0,
        },
        "completeness": {},  # total_minor's completeness not known: that requirement fails
        "dq_score": None,
        "freshness_hours": 2.0,
        "sources": ["src_books"],
    }
}


def manifest(tool_id: str, version: str, name: str, **extra: Any) -> dict[str, Any]:
    doc = copy.deepcopy(dict(ref_manifest("ref.revenue_by_month")))
    doc |= {"id": tool_id, "version": version, "name": name} | extra
    return doc


async def import_version(
    control: Any, fake: ot.FakeRegistry, doc: dict[str, Any], *, published: bool = True
) -> None:
    """A version as staff import it, then publish it once its contract test passed (ADR-0112) unless ``published``
    is false."""
    staff = control.auth(control.tokens.staff("staff_ops-marketplace", ["staff_ops"], mfa=True))
    digest = fake.add(f"tools/{doc['id']}", ot.tool_image(doc))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control.state, "tool_registry_transport", fake.transport())
        r = await control.client.post(
            "/v1/admin/registry/tools",
            json={"repository": f"tools/{doc['id']}", "digest": digest},
            headers=staff,
        )
    assert r.status_code in (200, 201), r.text
    if published:
        await publish(control, doc["id"], doc["version"])


@pytest.fixture(scope="module")
async def tools(control: Any) -> dict[str, str]:
    """Four tools under one stem: revenue (two releases, a pre-release and a newer release not yet published), churn
    (an add-on price, one requirement), soon (a pre-release only) and draft (imported, never published): neither of the
    last two is offered."""
    fake = ot.FakeRegistry()
    stem = "m" + uuid.uuid4().hex[:8]
    ids = {"stem": stem, "revenue": f"{stem}.revenue", "churn": f"{stem}.churn", "soon": f"{stem}.soon"}
    ids["draft"] = f"{stem}.draft"
    for number in ("1.0.0", "1.1.0", "1.2.0-rc.1"):
        await import_version(
            control, fake, manifest(ids["revenue"], number, f"Revenue {stem}", requirements=NEEDS)
        )
    unpublished = manifest(ids["revenue"], "1.3.0", f"Revenue {stem}", requirements=NEEDS)
    await import_version(control, fake, unpublished, published=False)
    await import_version(control, fake, manifest(ids["draft"], "0.1.0", f"Draft {stem}"), published=False)
    churn = manifest(
        ids["churn"],
        "0.1.0",
        f"Churn {stem}",
        category="customers.churn",
        kind="forecast",
        description="Which members may leave next month.",
        tier_hint={"primary_eligible": False, "addon_price": PRICE},
        requirements={"path": "entities.payment.history.months", "op": "gte", "value": 3},
        schedule_default=None,
    )
    await import_version(control, fake, churn)
    await import_version(control, fake, manifest(ids["soon"], "0.1.0-rc.1", f"Soon {stem}"))
    return ids


@pytest.fixture(scope="module")
async def org(control: Any, tools: dict[str, str], s3_client: Any) -> dict[str, Any]:
    """An organisation with six months of invoices, assessed once after the tools were imported."""
    token, org = await control.signup("Marketplace Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    await seed_drp(registry, org, entities=INVOICES, revenue_model=["subscription"])
    acts = toolkit.AssessmentActivities(
        control.settings,
        control.state.db,
        control.state.workflows.activities.vault,
        None,
        control.state.config,
    )
    await acts.assess(AssessInput(org["id"], org["tenant_id"], ["person"]))
    return {**org, "headers": control.auth(token, org["id"])}


async def get(control: Any, org: dict[str, Any], path: str, **params: str) -> Any:
    return await control.client.get(path, params=params, headers=org["headers"])


async def test_the_marketplace_offers_each_tool_at_the_version_assessed(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    r = await get(control, org, "/v1/registry/tools", q=tools["stem"])
    assert r.status_code == 200, r.text
    page = r.json()
    assert [(t["id"], t["version"]) for t in page["items"]] == [
        (tools["churn"], "0.1.0"),  # by name: Churn before Revenue
        (
            tools["revenue"],
            "1.1.0",
        ),  # the newest published release; a pre-release is never offered, nor an unpublished version (draft)
    ]
    churn, revenue = page["items"]
    assert churn == {
        "id": tools["churn"],
        "name": f"Churn {tools['stem']}",
        "category": "customers.churn",
        "kind": "forecast",
        "description": "Which members may leave next month.",
        "version": "0.1.0",
        "primary_eligible": False,
        "addon_price": PRICE,
        "outputs": ["kpi", "timeseries"],
    }
    assert (revenue["addon_price"], revenue["primary_eligible"], revenue["category"]) == (
        None,
        True,
        "finance.revenue",
    )
    categories = {
        c["category"]: c["count"] for c in page["categories"]
    }  # every offered tool's, whatever q says
    assert categories["customers"] >= 1 and categories["finance"] >= 1
    assert list(categories) == sorted(categories)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"category": "customers"}, ["churn"]),  # a category above the tool's
        ({"category": "finance.revenue"}, ["revenue"]),  # the tool's own
        ({"category": "fin"}, []),  # a whole category only, never a prefix of one
        ({"category": "customers.churn.next"}, []),
    ],
)
async def test_the_marketplace_filters_by_category(
    control: Any, org: dict[str, Any], tools: dict[str, str], params: dict[str, str], expected: list[str]
) -> None:
    r = await get(control, org, "/v1/registry/tools", q=tools["stem"], **params)
    assert r.status_code == 200, r.text
    assert [t["id"] for t in r.json()["items"]] == [tools[k] for k in expected]


async def test_the_marketplace_searches_names_descriptions_and_ids(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    async def found(q: str) -> list[str]:
        r = await get(control, org, "/v1/registry/tools", q=q)
        assert r.status_code == 200, r.text
        return [t["id"] for t in r.json()["items"] if t["id"].startswith(tools["stem"])]

    assert await found(f"  REVENUE {tools['stem'].upper()} ") == [tools["revenue"]]  # case and spaces ignored
    assert tools["churn"] in await found("members may leave")
    assert await found(tools["churn"]) == [tools["churn"]]
    assert await found(tools["soon"]) == [] and await found(tools["draft"]) == []
    whole = await get(control, org, "/v1/registry/tools")
    assert {tools["churn"], tools["revenue"]} <= {t["id"] for t in whole.json()["items"]}


@pytest.mark.parametrize(
    "params",
    [{"q": "x" * 101}, {"category": "Finance"}, {"category": "finance..revenue"}, {"category": "a.b.c.d"}],
)
async def test_the_marketplace_refuses_odd_searches(
    control: Any, org: dict[str, Any], params: dict[str, str]
) -> None:
    assert (await get(control, org, "/v1/registry/tools", **params)).status_code == 422


async def test_one_tool_says_what_it_needs_in_words(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    r = await get(control, org, f"/v1/registry/tools/{tools['revenue']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["version"], body["reads"], body["schedule_default"]) == (
        "1.1.0",  # the newest published release: 1.3.0 is imported only (ADR-0112)
        ["invoice", "payment"],
        ref_manifest("ref.revenue_by_month")["schedule_default"],
    )
    assert body["requirements"] == [
        {"index": 0, "text": "invoice data"},
        {"index": 1, "text": "at least 1 month of invoice data"},
        {"index": 2, "text": "invoice data with total minor filled in on 90% of rows"},
    ]
    churn = (await get(control, org, f"/v1/registry/tools/{tools['churn']}")).json()
    assert churn["requirements"] == [{"index": 0, "text": "at least 3 months of payment data"}]
    assert churn["schedule_default"] is None and churn["addon_price"] == PRICE

    for missing in (tools["soon"], tools["draft"], f"{tools['stem']}.nothing"):
        gone = await get(control, org, f"/v1/registry/tools/{missing}")
        assert (
            gone.status_code == 404 and gone.json()["detail"] == "There is no such tool in the marketplace."
        )
    assert (await get(control, org, "/v1/registry/tools/Not-A-Tool")).status_code == 422


async def test_the_recommendation_records_each_requirement_held_or_not(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    r = await get(control, org, "/v1/toolkit/recommendation")
    assert r.status_code == 200, r.text
    items = {i["tool_id"]: i for i in r.json()["items"]}
    assert items[tools["revenue"]]["requirements"] == [
        {"index": 0, "held": True},  # invoices are there
        {"index": 1, "held": True},  # six months of them
        {"index": 2, "held": False},  # how complete their totals are is not known
    ]
    assert items[tools["churn"]]["requirements"] == [{"index": 0, "held": False}]  # no payments
    assert tools["soon"] not in items and tools["draft"] not in items


async def test_the_marketplace_needs_a_member(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    for path in ("/v1/registry/tools", f"/v1/registry/tools/{tools['revenue']}"):
        assert (await control.client.get(path)).status_code == 401
