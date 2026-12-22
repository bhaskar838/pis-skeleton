"""Shopify (P4-T7h, ADR-0136): a shop's orders, customers and products through the GraphQL Admin API.

What the connector relies on, from Shopify's developer documentation (the synthetic cassettes name its pages):

* **Signing in**: Shopify's OAuth at the shop's own host (the ``shopify`` provider, an ``account_host``): the
  owner names the shop (``shop``, ``<name>.myshopify.com``) and signs in there; the access token goes in
  ``X-Shopify-Access-Token`` and lasts an hour, refreshed by the acquire worker. A check reads the shop's name.
* **One address** (``POST /admin/api/2026-10/graphql.json``): the version is pinned, so a later default changes
  nothing until the connector's next version (Shopify supports each for a year). Every read is a query with
  ``first``, ``after`` and a search ``query``; a page's records are ``data.<root>.nodes`` and the next page starts
  after ``pageInfo.endCursor`` while ``hasNextPage`` holds (``ShopifyPages``).
* **Increments by last change**: ``updated_at:>='<cursor>' AND updated_at:<='<sync start>'`` sorted by
  ``UPDATED_AT``, oldest first; the cursor is ``updatedAt``. A first sync reads everything the app may see; orders
  older than 60 days only with ``read_all_orders`` (ADR-0136 §4).
* **Cost, not requests**: a query's cost is its fields' and pages', at most 1,000 points; a shop's bucket holds 2,000
  and refills 100 a second on the standard plan. Pages are sized to stay well under (orders 50, customers and
  products 100). A throttled query is answered **200** with ``errors[].extensions.code == "THROTTLED"``: read as the
  429 it means, waiting until the bucket holds the query's cost (``answer_status``). ``ACCESS_DENIED`` (a scope the
  app lacks) is a 403; any other error in a 200 is a changed API and fails the stream.
* **Values**: money as decimal text in a ``MoneyBag`` (``shopMoney``, the shop's currency); times RFC 3339 in UTC;
  IDs as global IDs (``gid://shopify/Order/…``). Only fields the reference documents for 2026-10, and no customer's
  address; names, e-mails and phones need Shopify's protected customer data approval (level 2).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import CheckResult, ResolvedConfig

API_VERSION = "2026-10"
SHOP = re.compile(r"[a-z0-9][a-z0-9-]{0,59}\.myshopify\.com")
GRAPHQL = f"/admin/api/{API_VERSION}/graphql.json"
MAX_WAIT_S = 60

_MONEY = "{ shopMoney { amount currencyCode } }"
ORDERS = f"""query Orders($first: Int!, $after: String, $query: String) {{
  orders(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {{
    nodes {{
      id name createdAt updatedAt processedAt cancelledAt test
      displayFinancialStatus displayFulfillmentStatus currencyCode
      totalPriceSet {_MONEY} subtotalPriceSet {_MONEY} totalTaxSet {_MONEY}
      totalDiscountsSet {_MONEY} totalRefundedSet {_MONEY}
      customer {{ id }}
    }}
    pageInfo {{ hasNextPage endCursor }}
  }}
}}"""
CUSTOMERS = """query Customers($first: Int!, $after: String, $query: String) {
  customers(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    nodes {
      id firstName lastName createdAt updatedAt numberOfOrders state tags
      defaultEmailAddress { emailAddress }
      defaultPhoneNumber { phoneNumber }
      amountSpent { amount currencyCode }
    }
    pageInfo { hasNextPage endCursor }
  }
}"""
PRODUCTS = """query Products($first: Int!, $after: String, $query: String) {
  products(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    nodes { id title handle status productType vendor createdAt updatedAt }
    pageInfo { hasNextPage endCursor }
  }
}"""
SHOP_QUERY = "query { shop { name } }"


class ShopifyPages(BasePaginator):
    """GraphQL's cursor paging: the next page starts after ``pageInfo.endCursor`` while ``hasNextPage`` holds."""

    def __init__(self, root: str) -> None:
        super().__init__()
        self.root = root
        self.after: str | None = None

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        info = ((response.json().get("data") or {}).get(self.root) or {}).get("pageInfo") or {}
        cursor = info.get("endCursor")
        if info.get("hasNextPage") is True and isinstance(cursor, str) and cursor:
            self.after = cursor
        else:
            self._has_next_page = False

    def update_request(self, request: Any) -> None:
        request.json = {**request.json, "variables": {**request.json["variables"], "after": self.after}}


def _search(start: str | None, end: str) -> str:
    """Shopify's search: changed from the cursor (inclusive) to the sync's start."""
    upper = f"updated_at:<='{end}'"
    return upper if start is None else f"updated_at:>='{start}' AND {upper}"


def _body(query: str, first: int) -> Callable[[str | None, str], Mapping[str, Any]]:
    def build(start: str | None, end: str) -> Mapping[str, Any]:
        return {"query": query, "variables": {"first": first, "after": None, "query": _search(start, end)}}

    return build


def _stream(root: str, query: str, first: int) -> RestStream:
    return RestStream(
        GRAPHQL,
        f"data.{root}.nodes",
        partial(ShopifyPages, root),
        cursor_kind="datetime",
        param_format="iso",
        method="POST",
        body=_body(query, first),
    )


def _wait_s(doc: Mapping[str, Any]) -> int:
    """How long until the bucket holds the throttled query's cost: its ``requestedQueryCost`` less what is
    available, at the restore rate; a second when the answer does not say, never more than a minute."""
    cost = (doc.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    try:
        short = float(cost["requestedQueryCost"]) - float(status["currentlyAvailable"])
        seconds = math.ceil(short / float(status["restoreRate"]))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 1
    return min(MAX_WAIT_S, max(1, seconds))


class Shopify(RestConnector):
    id = "shopify"
    version = "1.0.0"
    BASE_URL = "https://admin.shopify.com"  # a source's own is its shop's address
    START_SETTING = None
    CHECK = (GRAPHQL, {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "orders": _stream("orders", ORDERS, 50),
        "customers": _stream("customers", CUSTOMERS, 100),
        "products": _stream("products", PRODUCTS, 100),
    }

    @classmethod
    def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
        """The shop's own address (the simulator's when the deployment sets one); the API's path is in each request,
        so the simulator serves the cassettes' paths."""
        if cfg.base_url:
            return cfg.base_url
        shop = str(cfg.settings.get("shop") or "").strip().lower()
        if SHOP.fullmatch(shop) is None:
            raise ConnectorError("invalid_settings")
        return f"https://{shop}"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"X-Shopify-Access-Token": cfg.credentials.get("access_token", "")}

    def answer_status(self, response: requests.Response) -> int:
        """A 200 with errors: ``THROTTLED`` is a 429 with ``Retry-After``, ``ACCESS_DENIED`` a 403, anything else a
        changed API (422, never retried)."""
        if response.status_code != 200:
            return response.status_code
        try:
            doc = response.json()
        except ValueError:
            return response.status_code  # not JSON: the page's reader says so
        errors = doc.get("errors") if isinstance(doc, Mapping) else None
        if not errors:
            return response.status_code
        codes = {
            ((e.get("extensions") or {}).get("code") if isinstance(e, Mapping) else None)
            for e in (errors if isinstance(errors, list) else [errors])
        }
        if "THROTTLED" in codes:
            response.headers["Retry-After"] = str(_wait_s(doc))
            return 429
        return 403 if "ACCESS_DENIED" in codes else 422

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        """The token and the shop, by reading the shop's name."""
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        try:
            doc = self.call(cfg, "POST", GRAPHQL, json={"query": SHOP_QUERY}).json()
        except ConnectorError as exc:
            return CheckResult(False, exc.reason)
        except (requests.ConnectionError, requests.Timeout):
            return CheckResult(False, "unreachable")
        except ValueError:
            return CheckResult(False, "vendor_error")
        shop = (doc.get("data") or {}).get("shop") if isinstance(doc, Mapping) else None
        return CheckResult(True) if isinstance(shop, Mapping) else CheckResult(False, "vendor_error")
