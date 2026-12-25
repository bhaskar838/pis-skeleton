"""The connectors an image ships (ADR-0117): loaded from entry points, each checked before the worker starts."""

from __future__ import annotations

from importlib.metadata import EntryPoint
from typing import Any, ClassVar

import pytest

from acquire_worker.connectors import (
    DATABASE_ENTRY_POINTS,
    ENTRY_POINTS,
    ConnectorLoadError,
    ConnectorRegistry,
    load_connectors,
    over_https,
    spec_sha256,
)
from acquire_worker.table_syncs import TablesReader
from acquire_worker.testing import SHOP_SPEC, Shop
from acquire_worker.worker import READERS
from dcs_connector_sdk.sql.odbc import Odbc
from dcs_connector_sdk.sql.testing import SPEC as LITE_SPEC
from dcs_connector_sdk.sql.testing import Lite
from dcs_contracts.connector_spec import WAREHOUSES, is_warehouse


def entry(name: str, target: str) -> EntryPoint:
    return EntryPoint(name, target, ENTRY_POINTS)


def test_connectors_load_from_their_entry_points() -> None:
    registry = load_connectors([entry("shop", "acquire_worker.testing:Shop")])
    shipped = registry.get("shop")
    assert shipped is not None and shipped.cls is Shop and (shipped.id, shipped.version) == ("shop", "1.0.0")
    assert shipped.sha256 == spec_sha256(Shop().spec()) and len(registry) == 1
    assert [s.id for s in registry.shipped()] == ["shop"]
    assert registry.get(None) is None and registry.get("hubspot") is None


def test_the_image_ships_the_workspaces_connectors() -> None:
    registry = load_connectors()  # every workspace member under the two entry point groups, as the image has
    assert [s.id for s in registry.shipped()] == [
        "amazon_seller",
        "bigquery",
        "dropbox",
        "freshdesk",
        "freshsales",
        "google_ads",
        "google_analytics_4",
        "google_drive",
        "google_search_console",
        "hubspot",
        "klaviyo",
        "leadsquared",
        "linkedin_ads",
        "mailchimp",
        "mariadb",
        "meta_ads",
        "mongodb",
        "mssql",
        "mysql",
        "odbc",
        "odoo",
        "onedrive",
        "oracle",
        "paypal",
        "pipedrive",
        "postgres",
        "quickbooks_online",
        "razorpay",
        "salesforce",
        "shopify",
        "snowflake",
        "stripe",
        "woocommerce",
        "xero",
        "zendesk",
        "zoho_books",
        "zoho_crm",
    ]
    shipped = registry.get("razorpay")
    assert shipped is not None and shipped.version == "1.1.0" and len(shipped.sha256) == 64
    postgres = registry.database("postgres")
    assert postgres is not None and postgres.spec["database"]["engine"] == "postgres"
    assert registry.get("postgres") is None and registry.database("razorpay") is None
    # what syncs once a day, and what S-04 asks no certificate of, are told by these names (ADR-0173)
    over = {s.id for s in registry.shipped() if is_warehouse(s.spec)}
    assert over == {s.id for s in registry.shipped() if registry.database(s.id) and over_https(s)}
    assert over <= set(WAREHOUSES)


def test_a_source_reaches_only_a_connector_of_its_own_channel() -> None:
    registry = ConnectorRegistry({"shop": Shop}, {"lite": Lite})
    api, database = registry.of("api", "shop"), registry.of("database", "lite")
    assert api is not None and api.cls is Shop and database is not None and database.cls is Lite
    assert (database.id, database.version) == ("lite", "1.0.0") and len(registry) == 2
    assert registry.of("api", "lite") is None and registry.of("database", "shop") is None
    assert registry.of("upload", "shop") is None and registry.of("database", None) is None


def test_what_only_the_bridge_reads_is_no_source_of_dcs_own() -> None:
    """Its spec describes the tables an agent finds; a source that names it for DCS to read is refused (ADR-0180)."""
    registry = ConnectorRegistry({}, {"odbc": Odbc})
    described = registry.database("odbc")
    assert described is not None and described.spec["database"]["default_namespaces"] == ["dbo", "public"]
    assert registry.of("database", "odbc") is registry.of("api", "odbc") is None
    tables = {adapter for adapter, reader in READERS.items() if isinstance(reader, TablesReader)}
    assert tables == {"sql", "odbc"} and all(r.adapter == adapter for adapter, r in READERS.items())


class NotLite(Lite):
    id = "other"


class LiteWithoutItsBlock(Lite):
    SPEC_DOC: ClassVar[dict[str, Any]] = {**SHOP_SPEC, "connector": "lite"}


class DatabaseSpecOnAnApi(Shop):
    id = "lite"
    SPEC_DOC: ClassVar[dict[str, Any]] = LITE_SPEC
    STREAMS: ClassVar[dict[str, Any]] = {}


@pytest.mark.parametrize(
    ("classes", "databases", "message"),
    [
        ({}, {"lite": Shop}, "not a TableConnector"),
        ({}, {"lite": NotLite}, "names another ID"),
        ({}, {"lite": LiteWithoutItsBlock}, "ValueError"),
        ({"lite": DatabaseSpecOnAnApi}, {}, "a database's spec on an API's connector"),
        ({"lite": type("L", (Shop,), {"id": "lite", "SPEC_DOC": {**SHOP_SPEC, "connector": "lite"}})},
         {"lite": Lite}, "an API's and a database's"),
    ],
)  # fmt: skip
def test_a_database_connector_that_cannot_be_used_stops_the_worker(
    classes: dict[str, Any], databases: dict[str, Any], message: str
) -> None:
    with pytest.raises(ConnectorLoadError, match=message):
        ConnectorRegistry(classes, databases)


def test_database_connectors_load_from_their_own_entry_points() -> None:
    lite = EntryPoint("lite", "dcs_connector_sdk.sql.testing:Lite", DATABASE_ENTRY_POINTS)
    registry = load_connectors(databases=[lite])
    assert [s.id for s in registry.shipped()] == ["lite"]
    with pytest.raises(ConnectorLoadError, match="two entry"):
        load_connectors(databases=[lite, lite])


def test_the_spec_hash_ignores_key_order() -> None:
    reordered = dict(reversed(list(SHOP_SPEC.items())))
    assert spec_sha256(reordered) == spec_sha256(SHOP_SPEC)  # type: ignore[arg-type]
    assert spec_sha256({**SHOP_SPEC, "version": "1.0.1"}) != spec_sha256(SHOP_SPEC)  # type: ignore[arg-type]


class Renamed(Shop):
    id = "other"


class BadSpec(Shop):
    SPEC_DOC: ClassVar[dict[str, Any]] = {**SHOP_SPEC, "streams": []}


class WrongVersion(Shop):
    version = "2.0.0"


@pytest.mark.parametrize(
    ("found", "message"),
    [
        (
            [entry("shop", "acquire_worker.testing:Shop"), entry("shop", "acquire_worker.testing:Shop")],
            "two entry",
        ),
        ([entry("shop", "acquire_worker.testing:Nothing")], "AttributeError"),
        ([entry("shop", "acquire_worker.nowhere:Shop")], "ModuleNotFoundError"),
        ([entry("other", "acquire_worker.testing:Shop")], "names another ID"),
        ([entry("shop", "acquire_worker.testing:SHOP_SPEC")], "not a RestConnector"),
    ],
)
def test_a_connector_that_cannot_be_used_stops_the_worker(found: list[EntryPoint], message: str) -> None:
    with pytest.raises(ConnectorLoadError, match=message):
        load_connectors(found)


@pytest.mark.parametrize(
    ("cls", "message"),
    [(BadSpec, "ConnectorSpecError"), (WrongVersion, "ValueError"), (Renamed, "names another ID")],
)
def test_a_connector_whose_spec_does_not_hold_is_refused(cls: type[Shop], message: str) -> None:
    with pytest.raises(ConnectorLoadError, match=message):
        ConnectorRegistry({"shop": cls})
