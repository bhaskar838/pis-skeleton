"""The Acquisition Router's rules (SPEC §5.2, ADR-0129), the owner's list as the plan reads it, and its limits."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from control_api.acquisition import Known, Route, lines, route
from control_api.schemas import AcquisitionPlanIn
from dcs_common.problem import ProblemError

CRM = Known("crm_x", "CRM X", "cloud", "FULL", connector="crm_x", auth=("oauth2",))


def known(**changes: Any) -> Known:
    fields = {"id": "x", "display_name": "X", "deployment": "cloud", "coverage": "FULL"} | changes
    return Known(**fields)


@pytest.mark.parametrize(
    ("entry", "deployment", "expected"),
    [
        # 2. a connector DCS ships: the API; a sign-in is little work, keys a little more
        (CRM, None, Route("API", "LOW", coverage="FULL", connector_id="crm_x")),
        (
            known(connector="pay", auth=("api_key_pair",), coverage="PARTIAL"),
            None,
            Route("API", "MED", coverage="PARTIAL", connector_id="pay"),
        ),
        # PARTIAL with named gaps: files beside it, or the browser recipe when there is one
        (
            known(
                connector="pay", auth=("api_key",), coverage="PARTIAL", gaps=("payouts",), guide="guides/p.md"
            ),
            None,
            Route(
                "API",
                "MED",
                complement="FILE",
                coverage="PARTIAL",
                missing=("payouts",),
                connector_id="pay",
                guide_id="guides/p.md",
            ),
        ),
        (
            known(
                connector="pay", auth=("oauth2",), coverage="PARTIAL", gaps=("payouts",), recipe="pay_portal"
            ),
            None,
            Route(
                "API",
                "LOW",
                complement="BROWSER",
                coverage="PARTIAL",
                missing=("payouts",),
                connector_id="pay",
                recipe_id="pay_portal",
            ),
        ),
        # no connector shipped, or an API that reaches too little: not the API
        (known(coverage="FULL"), None, Route("FILE", "HIGH", options=("BROWSER",))),
        (known(connector="ev", coverage="EVENTS_ONLY"), None, Route("FILE", "HIGH", options=("BROWSER",))),
        # 3. on the premises: the Bridge with an adapter, the database for a self-hosted engine, else files
        (
            known(deployment="desktop", coverage="NONE", adapter="tally", guide="guides/t.md"),
            None,
            Route("BRIDGE", "HIGH", guide_id="guides/t.md"),
        ),
        (
            known(deployment="self_hosted", coverage="NONE", engine="postgres"),
            None,
            Route("DATABASE", "HIGH"),
        ),
        (
            known(deployment="desktop", coverage="NONE", engine="mssql"),
            None,
            Route("FILE", "HIGH", options=("CONCIERGE",)),
        ),
        (
            known(deployment="desktop", coverage="NONE", guide="guides/b.md"),
            None,
            Route("FILE", "MED", options=("CONCIERGE",), guide_id="guides/b.md"),
        ),
        # a hybrid entry runs where the owner says; a cloud one ignores the owner's word
        (
            known(deployment="hybrid", coverage="NONE", adapter="busy"),
            "desktop",
            Route("BRIDGE", "HIGH"),
        ),
        (
            known(deployment="hybrid", coverage="NONE", adapter="busy"),
            "cloud",
            Route("FILE", "HIGH", options=("BROWSER",)),
        ),
        (known(coverage="NONE", adapter="busy"), "desktop", Route("FILE", "HIGH", options=("BROWSER",))),
        # 4. a published browser recipe; 5. files, the AI navigator as the option
        (known(coverage="EXPORT_ONLY", recipe="portal"), None, Route("BROWSER", "MED", recipe_id="portal")),
        (
            known(coverage="EXPORT_ONLY", guide="guides/e.md"),
            None,
            Route("FILE", "MED", options=("BROWSER",), guide_id="guides/e.md"),
        ),
        # not in the catalog: files, the navigator for a web app, DCS's people
        (None, None, Route("FILE", "HIGH", options=("BROWSER", "CONCIERGE"))),
        (None, "cloud", Route("FILE", "HIGH", options=("BROWSER", "CONCIERGE"))),
        (None, "desktop", Route("FILE", "HIGH", options=("CONCIERGE",))),
        (None, "self_hosted", Route("FILE", "HIGH", options=("CONCIERGE",))),
    ],
)
def test_the_routers_rules(entry: Known | None, deployment: str | None, expected: Route) -> None:
    assert route(entry, deployment) == expected


@pytest.mark.parametrize(
    ("channel", "built", "offered"),
    [
        ("API", True, "API"),
        ("FILE", True, "FILE"),
        ("BRIDGE", False, "FILE"),
        ("DATABASE", False, "FILE"),
        ("BROWSER", False, "FILE"),
        ("CONCIERGE", False, "FILE"),
    ],
)
def test_a_channel_not_built_yet_offers_files_meanwhile(channel: str, built: bool, offered: str) -> None:
    decided = Route(channel, "HIGH")
    assert (decided.built, decided.offered) == (built, offered)


def test_an_entry_is_read_from_its_seed_and_named_connector_only_when_shipped() -> None:
    spec = {
        "channels": {
            "api": {"coverage": "PARTIAL", "auth": ["oauth2"], "gaps": ["quotes"]},
            "browser": {"recipe": "crm_portal"},
            "bridge": {"adapter": None},
            "file": {"export_guide": "guides/crm.md"},
        }
    }
    row = SimpleNamespace(
        id="crm", display_name="CRM", deployment="cloud", coverage="PARTIAL", connector_id="crm", spec=spec
    )
    shipped = Known.of(SimpleNamespace(**vars(row), shipped=True))
    assert shipped == Known(
        "crm",
        "CRM",
        "cloud",
        "PARTIAL",
        connector="crm",
        auth=("oauth2",),
        gaps=("quotes",),
        recipe="crm_portal",
        guide="guides/crm.md",
    )
    assert Known.of(SimpleNamespace(**vars(row), shipped=False)).connector is None


def test_the_list_is_read_once_per_tool_in_the_owners_order() -> None:
    body = AcquisitionPlanIn.model_validate(
        {
            "tools": [
                {"name": "Razorpay", "catalog_id": "razorpay"},
                {"name": "  Zoho  Bks "},
                {"name": "ZOHO bks"},
                {"name": "Razorpay Payments", "catalog_id": "razorpay"},
                {"name": "Tally.ERP 9", "deployment": "desktop"},
            ]
        }
    )
    found = lines(body)
    assert [(line.key, line.match, line.label) for line in found] == [
        ("razorpay", "picked", "Razorpay"),
        ("free:zoho bks", "none", "Zoho  Bks"),
        ("free:tally erp 9", "none", "Tally.ERP 9"),
    ]
    assert found[2].deployment == "desktop"


def test_a_typed_tool_needs_letters_or_digits() -> None:
    body = AcquisitionPlanIn.model_validate({"tools": [{"name": "Shopify"}, {"name": "?!"}]})
    with pytest.raises(ProblemError) as caught:
        lines(body)
    assert caught.value.status == 422
    assert caught.value.extensions == {"errors": ["/tools/1/name: no letters or digits"]}


@pytest.mark.parametrize(
    "body",
    [
        {"tools": []},
        {"tools": [{"name": f"tool {i}"} for i in range(31)]},
        {"tools": [{"name": ""}]},
        {"tools": [{"name": "   "}]},
        {"tools": [{"name": "x" * 121}]},
        {"tools": [{"name": "X", "catalog_id": "Not An ID"}]},
        {"tools": [{"name": "X", "deployment": "mainframe"}]},
        {"tools": [{"name": "X", "extra": 1}]},
    ],
)
def test_the_lists_limits(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AcquisitionPlanIn.model_validate(body)
