"""The Acquisition Router's rules (SPEC §5.2, ADR-0129, ADR-0167), what this deployment can use of them for a tool, the
owner's list as the plan reads it, and its limits."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from control_api.acquisition import Known, Route, available, lines, route
from control_api.bridge_sources import ADAPTERS, CATALOG_ID
from control_api.catalog import ADAPTER_OF, BRIDGE_ADAPTERS, BRIDGE_ENGINES, adapter_of, catalog_dir, read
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
        # 3. on the premises: the Bridge first, a database there reached by its address as the other option
        (
            known(deployment="desktop", coverage="NONE", adapter="tally", guide="guides/t.md"),
            None,
            Route("BRIDGE", "HIGH", options=("FILE",), guide_id="guides/t.md"),
        ),
        (
            known(deployment="self_hosted", coverage="NONE", engine="postgres", adapter="sql"),
            None,
            Route("BRIDGE", "HIGH", options=("DATABASE", "FILE")),
        ),
        (  # a database that is one file has no address
            known(deployment="desktop", coverage="NONE", engine="sqlite", adapter="files"),
            None,
            Route("BRIDGE", "HIGH", options=("FILE",)),
        ),
        (  # an engine the Bridge has no adapter for
            known(deployment="self_hosted", coverage="NONE", engine="mongodb"),
            None,
            Route("DATABASE", "HIGH", options=("FILE",)),
        ),
        # an engine is read from its database wherever it runs (P4-Q11); only the owner's word moves a hybrid one
        (
            known(coverage="NONE", engine="snowflake", guide="guides/s.md"),
            None,
            Route("DATABASE", "MED", options=("FILE",), guide_id="guides/s.md"),
        ),
        (
            known(deployment="hybrid", coverage="NONE", engine="postgres", adapter="sql"),
            None,
            Route("DATABASE", "MED", options=("FILE",)),
        ),
        (
            known(deployment="hybrid", coverage="NONE", engine="postgres", adapter="sql"),
            "desktop",
            Route("BRIDGE", "HIGH", options=("DATABASE", "FILE")),
        ),
        # an app with a connector is read by it, wherever else its data is kept
        (
            known(connector="ga4", auth=("oauth2",), engine="bigquery", engine_shipped=True),
            None,
            Route("API", "LOW", coverage="FULL", connector_id="ga4"),
        ),
        (
            known(deployment="desktop", coverage="NONE", guide="guides/b.md"),
            None,
            Route("FILE", "MED", options=("BRIDGE", "CONCIERGE"), guide_id="guides/b.md"),
        ),
        # a hybrid entry runs where the owner says; a cloud one ignores the owner's word
        (
            known(deployment="hybrid", coverage="NONE", adapter="busy"),
            "desktop",
            Route("BRIDGE", "HIGH", options=("FILE",)),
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
        (None, "desktop", Route("FILE", "HIGH", options=("BRIDGE", "CONCIERGE"))),
        (None, "self_hosted", Route("FILE", "HIGH", options=("BRIDGE", "CONCIERGE"))),
    ],
)
def test_the_routers_rules(entry: Known | None, deployment: str | None, expected: Route) -> None:
    assert route(entry, deployment) == expected


POSTGRES = known(engine="postgres", adapter="sql", engine_shipped=True)
MYSQL = known(engine="mysql", adapter="sql")  # its connector is not in this release
MARIADB = known(engine="mariadb", adapter="sql", engine_shipped=True)
MSSQL = known(engine="mssql", adapter="sql", engine_shipped=True)
NEWER = known(engine="duck", adapter="sql", engine_shipped=True)  # one the Bridge does not speak to


@pytest.mark.parametrize(
    ("entry", "channel", "options", "now"),
    [
        (CRM, "API", (), ["API"]),
        (known(), "API", (), ["FILE"]),  # its connector was taken away
        (POSTGRES, "DATABASE", ("FILE",), ["DATABASE", "FILE"]),
        (MYSQL, "DATABASE", ("FILE",), ["FILE"]),
        (POSTGRES, "BRIDGE", ("DATABASE", "FILE"), ["BRIDGE", "DATABASE", "FILE"]),
        (MARIADB, "BRIDGE", ("DATABASE", "FILE"), ["BRIDGE", "DATABASE", "FILE"]),
        (MSSQL, "BRIDGE", ("DATABASE", "FILE"), ["BRIDGE", "DATABASE", "FILE"]),
        (NEWER, "BRIDGE", ("DATABASE", "FILE"), ["DATABASE", "FILE"]),
        (MYSQL, "BRIDGE", ("DATABASE", "FILE"), ["FILE"]),
        (known(adapter="tally"), "BRIDGE", ("FILE",), ["BRIDGE", "FILE"]),
        (known(adapter="quickbooks_desktop"), "BRIDGE", ("FILE",), ["FILE"]),
        (known(), "FILE", ("BROWSER",), ["FILE"]),
        (known(recipe="portal"), "BROWSER", (), ["FILE"]),
        (None, "FILE", ("BROWSER", "CONCIERGE"), ["FILE"]),
        # software that only exports files: by hand, or from the folder they are kept in (ADR-0168)
        (known(), "FILE", ("BRIDGE", "CONCIERGE"), ["FILE", "BRIDGE"]),
        (None, "FILE", ("BRIDGE", "CONCIERGE"), ["FILE", "BRIDGE"]),
        (known(adapter="files", engine="sqlite"), "BRIDGE", ("FILE",), ["BRIDGE", "FILE"]),
        # an engine DCS has no connector of, through the driver its owner's computer has (ADR-0180)
        (known(adapter="odbc", engine="firebird"), "BRIDGE", ("DATABASE", "FILE"), ["BRIDGE", "FILE"]),
        (None, "BRIDGE", ("FILE",), ["FILE"]),  # the operator took the entry off the catalog
    ],
)
def test_what_this_deployment_can_use_for_a_tool_now(
    entry: Known | None, channel: str, options: tuple[str, ...], now: list[str]
) -> None:
    assert available(entry, channel, options) == now


def test_the_bridge_is_offered_for_the_adapters_s07_makes_sources_of() -> None:
    assert set(CATALOG_ID) <= BRIDGE_ADAPTERS <= set(ADAPTERS)
    assert {ADAPTER_OF[engine] for engine in BRIDGE_ENGINES} == {"sql"}


def test_the_releases_seeds_reach_the_bridge_by_their_own_adapter_or_their_engines() -> None:
    found = {e.id: adapter_of(e.doc) for e in read(catalog_dir())}
    assert found["tally_prime"] == "tally" and found["quickbooks_desktop"] == "quickbooks_desktop"
    assert found["postgres"] == "sql" and found["matomo"] == "sql"  # Matomo keeps its data in MySQL
    assert found["sqlite"] == "files" and found["firebird"] == found["microsoft_access"] == "odbc"
    assert found["mongodb"] is None and found["razorpay"] is None
    assert set(ADAPTER_OF) <= {
        (e.doc["channels"].get("database") or {}).get("engine") for e in read(catalog_dir())
    }


def test_an_entry_is_read_from_its_seed_and_named_connector_only_when_shipped() -> None:
    spec = {
        "channels": {
            "api": {"coverage": "PARTIAL", "auth": ["oauth2"], "gaps": ["quotes"]},
            "browser": {"recipe": "crm_portal"},
            "bridge": {"adapter": None},
            "database": {"engine": "mysql"},
            "file": {"export_guide": "guides/crm.md"},
        }
    }
    row = SimpleNamespace(
        id="crm",
        display_name="CRM",
        deployment="cloud",
        coverage="PARTIAL",
        connector_id="crm",
        spec=spec,
        database_shipped=False,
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
        adapter="sql",
        engine="mysql",
        guide="guides/crm.md",
    )
    assert Known.of(SimpleNamespace(**vars(row), shipped=False)).connector is None
    row.database_shipped = True
    assert Known.of(SimpleNamespace(**vars(row), shipped=False)).engine_shipped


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
