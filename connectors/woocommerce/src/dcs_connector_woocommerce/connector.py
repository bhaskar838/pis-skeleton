"""WooCommerce (P4-T7h, ADR-0136): a store's orders, customers and products through its REST API.

What the connector relies on, from WooCommerce's REST API documentation and a store recorded on DCS's build server (the
cassettes are recordings, P4-Q1):

* **The store's own address**: WooCommerce runs on the business's WordPress, so the owner types its https address
  (``url``, a spec ``hosts`` setting the egress guard allows); the API is ``/wp-json/wc/v3`` under it.
* **Signing in**: a REST API key the owner makes in WooCommerce (Settings, Advanced, REST API) with read access: the
  consumer key and secret as HTTP Basic auth, which WooCommerce takes over https only. A check lists one order.
* **Lists**: a JSON array, ``per_page`` 100, by ``page`` up to the ``X-WP-TotalPages`` header (``WooPages``).
  ``_fields`` asks only for the fields the templates and the cursor read: no addresses, no notes, no metadata.
* **Increments by last change**: orders and products by ``modified_after`` (the cursor, inclusive) and
  ``modified_before`` (the sync's start) in UTC (``dates_are_gmt``), sorted by ``modified``, oldest first; the cursor
  is ``date_modified_gmt``. Customers take no such filter (the store's own route says so: ``orderby`` is ``id``,
  ``include``, ``name`` or ``registered_date``, and WordPress ignores a parameter a route does not name), so they
  are read whole on each sync, by ID; the loader keeps one row per customer. Only the ``customer`` role, WooCommerce's
  own for shoppers: the store's staff are not its customers.
* **Values**: amounts as decimal text in the store's currency, times without a zone (``_gmt``: UTC), IDs as
  integers.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar
from urllib.parse import urlsplit

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator
from requests.auth import HTTPBasicAuth

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

API = "/wp-json/wc/v3"
KEY = re.compile(r"ck_[A-Za-z0-9]{20,64}")  # WooCommerce writes 40 hex digits
SECRET = re.compile(r"cs_[A-Za-z0-9]{20,64}")
PER_PAGE = "100"
ORDER_FIELDS = (
    "id,number,status,currency,date_created_gmt,date_modified_gmt,date_paid_gmt,date_completed_gmt,total,total_tax,"
    "discount_total,shipping_total,customer_id,payment_method,payment_method_title,created_via"
)
CUSTOMER_FIELDS = "id,date_created_gmt,date_modified_gmt,email,first_name,last_name,role,is_paying_customer"
PRODUCT_FIELDS = "id,name,slug,sku,type,status,price,regular_price,date_created_gmt,date_modified_gmt"


class WooPages(BasePaginator):
    """WordPress's paging: ``page`` from 1, up to the ``X-WP-TotalPages`` header; a page without it is the last."""

    def __init__(self) -> None:
        super().__init__()
        self.page = 1

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        total = response.headers.get("X-WP-TotalPages", "")
        if not total.isdigit() or self.page >= int(total):
            self._has_next_page = False
        else:
            self.page += 1

    def update_request(self, request: Any) -> None:
        request.params["page"] = str(self.page)


def _list(name: str, fields: str) -> RestStream:
    return RestStream(
        f"{API}/{name}",
        None,
        WooPages,
        params={
            "per_page": PER_PAGE,
            "orderby": "modified",
            "order": "asc",
            "dates_are_gmt": "true",
            "modified_after": "{start}",
            "modified_before": "{end}",
            "_fields": fields,
        },
        cursor_kind="datetime",
        param_format="iso",
    )


class WooCommerce(RestConnector):
    id = "woocommerce"
    version = "1.0.0"
    BASE_URL = "https://woocommerce.com"  # a source's own is its store's address
    START_SETTING = None  # a store's whole history matters: every stream reads from the beginning
    CHECK = (f"{API}/orders", {"per_page": "1", "_fields": "id"})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "orders": _list("orders", ORDER_FIELDS),
        "customers": RestStream(
            f"{API}/customers",
            None,
            WooPages,
            params={
                "per_page": PER_PAGE,
                "orderby": "id",
                "order": "asc",
                "role": "customer",
                "_fields": CUSTOMER_FIELDS,
            },
        ),
        "products": _list("products", PRODUCT_FIELDS),
    }

    @classmethod
    def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
        """The store's https address (the simulator's when the deployment sets one); the API's path is in each
        request, so the simulator serves the cassettes' paths."""
        if cfg.base_url:
            return cfg.base_url
        url = cfg.settings.get("url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            raise ConnectorError("invalid_settings")
        return str(url).rstrip("/")

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return HTTPBasicAuth(str(cfg.credentials["consumer_key"]), str(cfg.credentials["consumer_secret"]))

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        """The spec's rules, then the key's and the secret's forms (``ck_`` and ``cs_`` and their characters)."""
        errors = super().settings_errors(cfg)
        key, secret = cfg.credentials.get("consumer_key"), cfg.credentials.get("consumer_secret")
        if key and KEY.fullmatch(key) is None:
            errors.append("/credentials/consumer_key: a WooCommerce consumer key")
        if secret and SECRET.fullmatch(secret) is None:
            errors.append("/credentials/consumer_secret: a WooCommerce consumer secret")
        return errors
