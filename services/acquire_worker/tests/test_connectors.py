"""The connectors an image ships (ADR-0117): loaded from entry points, each checked before the worker starts."""

from __future__ import annotations

from importlib.metadata import EntryPoint
from typing import Any, ClassVar

import pytest

from acquire_worker.connectors import (
    ENTRY_POINTS,
    ConnectorLoadError,
    ConnectorRegistry,
    load_connectors,
    spec_sha256,
)
from acquire_worker.testing import SHOP_SPEC, Shop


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
    registry = (
        load_connectors()
    )  # every workspace member under the dcs.connectors entry points, as the image has
    assert [s.id for s in registry.shipped()] == [
        "amazon_seller",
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
        "meta_ads",
        "odoo",
        "onedrive",
        "paypal",
        "pipedrive",
        "quickbooks_online",
        "razorpay",
        "salesforce",
        "shopify",
        "stripe",
        "woocommerce",
        "xero",
        "zendesk",
        "zoho_books",
        "zoho_crm",
    ]
    shipped = registry.get("razorpay")
    assert shipped is not None and shipped.version == "1.1.0" and len(shipped.sha256) == 64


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
