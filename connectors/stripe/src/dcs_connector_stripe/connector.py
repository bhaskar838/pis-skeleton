"""Stripe (P4-T7g, ADR-0135): charges, customers, invoices and refunds.

What the connector relies on, from Stripe's API reference (the synthetic cassettes name its pages):

* **Signing in**: a secret key, or better a restricted key with read permissions (``sk_`` or ``rk_``, live or test),
  as a bearer token over https. Every request pins the API version the reference documents (``Stripe-Version``), so
  the objects' shape does not follow the account's default version. A check lists one customer.
* **Lists** (``GET /v1/<objects>``): ``{"object": "list", "data": [...], "has_more"}``, newest first, 100 a page; the
  next page starts after the last record's ID (``starting_after``, ``StripePages``) while ``has_more`` holds.
* **Increments by creation**: records created since the cursor (``created[gte]``, Unix seconds); the cursor is
  ``created``. Stripe filters by nothing else: a charge refunded or an invoice paid after it was first read keeps its
  first state until the stream is read again in full (a full refresh), and Stripe's events (30 days) are a later
  version's way to follow changes (ADR-0135 §2).
* **Values**: amounts in the currency's smallest unit (integers), currencies in lower case, times as Unix seconds.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

API_VERSION = "2026-12-16.endive"
LIMIT = "100"
KEY = re.compile(r"(sk|rk)_(live|test)_[A-Za-z0-9]{8,247}")
OBJECTS = ("charges", "customers", "invoices", "refunds")


class StripePages(BasePaginator):
    """The next page starts after the last record's ID, while the list says it has more."""

    def __init__(self) -> None:
        super().__init__()
        self.after: str | None = None

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        more = response.json().get("has_more") is True
        last = data[-1].get("id") if data and isinstance(data[-1], Mapping) else None
        if not more or not isinstance(last, str):
            self._has_next_page = False
        else:
            self.after = last

    def update_request(self, request: Any) -> None:
        request.params["starting_after"] = self.after


def _list(name: str) -> RestStream:
    return RestStream(
        f"/v1/{name}",
        "data",
        StripePages,
        params={"limit": LIMIT, "created[gte]": "{start}"},
        cursor_kind="datetime",
        param_format="unix",
    )


class _Bearer(requests.auth.AuthBase):
    def __init__(self, key: str) -> None:
        self.key = key

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.key}"
        return r

    def __repr__(self) -> str:
        return "_Bearer(...)"


class Stripe(RestConnector):
    id = "stripe"
    version = "1.0.0"
    BASE_URL = "https://api.stripe.com"
    START_SETTING = None  # a business's whole payment history matters
    CHECK = ("/v1/customers", {"limit": "1"})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {name: _list(name) for name in OBJECTS}

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Stripe-Version": API_VERSION}

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Bearer(str(cfg.credentials["secret_key"]))

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        key = cfg.credentials.get("secret_key")
        if key and KEY.fullmatch(key) is None:
            errors.append("/credentials/secret_key: a secret or restricted key")
        return errors
