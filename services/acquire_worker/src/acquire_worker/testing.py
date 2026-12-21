"""Test helpers for the acquire worker: ``Shop``, a small connector, and sessions that replay cassettes.

``Shop`` has an incremental stream with a cursor (``orders``, offset-paged from ``updated_since``), a stream read
whole (``customers``) and one nobody chooses by default (``refunds``); ``me``, ``orders`` and ``customers`` build
the synthetic interactions a test replays. ``Replaying`` stands in for the egress guard's session factory: each sync
gets the SDK's retrying session answering from the same cassettes, and the policies the worker asked for are kept for
the test to read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

import requests

from acquire_worker.egress import EgressPolicy
from dcs_connector_sdk.cassette import Cassette, ReplayAdapter
from dcs_connector_sdk.rest import RestConnector, RestStream, default_session
from dcs_connector_sdk.testing import cassette, interaction
from dcs_connector_sdk.types import ResolvedConfig

SHOP_KEY = "cassette-key"
AUTH = {"Authorization": f"Bearer {SHOP_KEY}"}
START = "1767225600"  # 2026-01-01 as the orders stream sends it
ORDERS: list[dict[str, Any]] = [
    {"id": "o1", "updated_at": "2026-02-01T08:00:00Z", "amount": 1200.50, "customer": {"city": "Pune"}},
    {"id": "o2", "updated_at": "2026-03-02T09:00:00Z", "amount": 80, "lines": [{"sku": "A"}, {"sku": "B"}]},
    {"id": "o3", "updated_at": "2026-03-05T00:00:00Z", "amount": "15"},
]
SHOP_SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "shop",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {
        "type": "object",
        "properties": {"start_date": {"type": "string", "title": "Read data from", "format": "date"}},
        "required": ["start_date"],
        "additionalProperties": False,
    },
    "streams": [
        {
            "name": "orders",
            "title": "Orders",
            "primary_key": ["id"],
            "cursor_field": "updated_at",
            "default": True,
        },
        {
            "name": "customers",
            "title": "Customers",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        },
        {
            "name": "refunds",
            "title": "Refunds",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
        },
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "scope": "credential"},
}


class Shop(RestConnector):
    id = "shop"
    version = "1.0.0"
    BASE_URL = "https://api.shop.test"
    SPEC_DOC = SHOP_SPEC
    CHECK = ("/v1/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "orders": RestStream(
            "/v1/orders",
            "data",
            {"type": "offset", "limit": 2, "total_path": "total"},
            params={"updated_since": "{start}"},
            cursor_kind="datetime",
            param_format="unix",
        ),
        "customers": RestStream("/v1/customers", "data", "single_page"),
        "refunds": RestStream("/v1/refunds", "data", "single_page"),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('api_key', '')}"}


def me(status: int = 200) -> dict[str, Any]:
    """The source's check."""
    return interaction("/v1/me", status=status, json={"id": "acct_1"}, request_headers=AUTH)


def orders(since: str = START, records: Sequence[Mapping[str, Any]] = ORDERS) -> list[dict[str, Any]]:
    """The orders stream from ``since``, two records a page."""
    pages = [list(records[i : i + 2]) for i in range(0, len(records), 2)] or [[]]
    return [
        interaction(
            "/v1/orders",
            {"updated_since": since, "offset": str(2 * n), "limit": "2"},
            json={"data": page, "total": len(records)},
            request_headers=AUTH,
        )
        for n, page in enumerate(pages)
    ]


def customers(*records: Mapping[str, Any]) -> dict[str, Any]:
    data = list(records) or [{"id": "c1", "name": "Asha"}]
    return interaction("/v1/customers", json={"data": data}, request_headers=AUTH)


def shop_cassette(*interactions: dict[str, Any]) -> Cassette:
    return cassette("shop", *interactions)


class Replaying:
    """A session factory answering from cassettes; ``policies``: the egress policy of each session asked for."""

    def __init__(self, *cassettes: Cassette, attempts: int = 2) -> None:
        self.replay = ReplayAdapter(*cassettes)
        self.attempts = attempts
        self.policies: list[EgressPolicy] = []

    def __call__(self, policy: EgressPolicy) -> requests.Session:
        self.policies.append(policy)
        session = default_session(max_attempts=self.attempts, backoff=0, max_delay_s=0)
        session.mount("https://", self.replay)
        session.mount("http://", self.replay)
        return session
