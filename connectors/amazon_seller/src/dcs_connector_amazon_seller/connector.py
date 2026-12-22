"""Amazon Seller (P4-T7i, ADR-0137): a seller's orders through the Selling Partner API.

What the connector relies on, from Amazon's SP-API documentation and its published models (the synthetic cassettes
name them; Amazon approves DCS's app before any call, even in its sandbox, so nothing here was recorded, P4-Q3):

* **Signing in**: Login with Amazon through the ``amazon`` provider (its consent page on the seller's Seller
  Central); the access token goes in ``x-amz-access-token`` and lasts an hour, refreshed by the acquire worker. Every
  request says who DCS is in ``user-agent``, as Amazon asks. No request is signed (SigV4 is not required).
* **Where**: the endpoint of the seller's region (``region``): ``eu`` serves Amazon India and Europe (the default),
  ``na`` the Americas, ``fe`` the Far East.
* **Orders** (``GET /orders/2026-01-01/orders``, ``searchOrders``; the v0 ``getOrders`` is deprecated): changed from
  ``lastUpdatedAfter`` (the cursor, inclusive; a first sync two years back, as far as Amazon keeps them) to
  ``lastUpdatedBefore``, two minutes before the sync's start as Amazon requires; with
  ``includedData=PROCEEDS,FULFILLMENT`` only (no buyer, no address); 100 a page, the next by ``paginationToken``
  while the answer has ``pagination.nextToken``. The cursor is ``lastUpdatedTime``. Every marketplace the seller
  sells in on the region's endpoint.
* **Rate**: 0.0056 requests a second with a burst of 20 (``searchOrders``' usage plan): a first sync of a large
  seller takes hours, an hourly sync a page or two.
* **Errors**: ``{"errors": [{"code", "message", "details"}]}``; a 403 whose code is ``Unauthorized`` is a token
  Amazon refused (``unauthorized``, so the token is refreshed); any other 403 is ``forbidden``. A check asks for one
  order changed in the last day.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

ORDERS = "/orders/2026-01-01/orders"
REGIONS = {"eu": "sellingpartnerapi-eu", "na": "sellingpartnerapi-na", "fe": "sellingpartnerapi-fe"}
USER_AGENT = "DCS-PIS/1.0 (Language=Python)"
HISTORY = timedelta(days=730)  # how far back Amazon keeps orders
SETTLE = timedelta(minutes=2)  # lastUpdatedBefore must be this far before the request
INCLUDED = "PROCEEDS,FULFILLMENT"


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def orders_window(start: str | None, end: str) -> Mapping[str, str]:
    """The search's bounds: from the cursor (else two years before the sync's start) to two minutes before it."""
    upper = _instant(end) - SETTLE
    return {"lastUpdatedAfter": start or _iso(upper - HISTORY), "lastUpdatedBefore": _iso(upper)}


class AmazonSeller(RestConnector):
    id = "amazon_seller"
    version = "1.0.0"
    BASE_URL = "https://sellingpartnerapi-eu.amazon.com"
    START_SETTING = None
    CHECK = (ORDERS, {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "orders": RestStream(
            ORDERS,
            "orders",
            {"type": "cursor", "cursor_path": "pagination.nextToken", "cursor_param": "paginationToken"},
            params={"includedData": INCLUDED, "maxResultsPerPage": "100"},
            cursor_kind="datetime",
            param_format="iso",
            query=orders_window,
        ),
    }

    @classmethod
    def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
        """The region's endpoint (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        host = REGIONS.get(str(cfg.settings.get("region") or "eu"))
        if host is None:
            raise ConnectorError("invalid_settings")
        return f"https://{host}.amazon.com"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"x-amz-access-token": cfg.credentials.get("access_token", ""), "user-agent": USER_AGENT}

    def check_request(self, cfg: ResolvedConfig) -> tuple[str, Mapping[str, str]]:
        """One order changed in the last day: the cheapest read that needs the seller's token."""
        since = _iso(self.clock() - timedelta(days=1))
        return ORDERS, {"lastUpdatedAfter": since, "maxResultsPerPage": "1"}

    def reason_for(self, response: requests.Response) -> CheckReason:
        if response.status_code == 403 and _first_code(response) == "Unauthorized":
            return "unauthorized"
        return super().reason_for(response)


def _first_code(response: requests.Response) -> str | None:
    try:
        errors = response.json().get("errors")
    except (ValueError, AttributeError):
        return None
    first = errors[0] if isinstance(errors, list) and errors else None
    code = first.get("code") if isinstance(first, Mapping) else None
    return code if isinstance(code, str) else None
