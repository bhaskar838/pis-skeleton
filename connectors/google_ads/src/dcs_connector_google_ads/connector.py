"""Google Ads (P4-T7j, ADR-0138): each ad's daily performance through the Google Ads API.

What the connector relies on, from Google's developer documentation (the synthetic cassettes name it):

* **Signing in**: Google's OAuth through the ``google`` provider (scope ``adwords``); the access token as a bearer
  token. Developer tokens were sunset on 2026-09-09: the API ignores one, and access is the Google Cloud project's
  (P4-Q2). An account reached through a manager account names the manager in ``login-customer-id``.
* **One query** (``POST /v26/customers/<id>/googleAds:search``, API v26, supported until November 2027): GAQL over
  ``ad_group_ad`` with ``segments.date``, so one row per ad per day, with its campaign and ad group, impressions,
  clicks, cost in micros, conversions and their value, and the account's currency. Pages of 10,000 (fixed), the next by
  ``pageToken`` while the answer has ``nextPageToken``.
* **Increments by day, with a lookback**: ``segments.date BETWEEN`` the cursor and the sync's day; conversions are
  counted days after the click, so every read starts 30 days before the cursor and reads those days again (ADR-0138
  §1); the loader keeps one row per ad and day. A first sync from ``start_date``, else a year back.
* **Values**: JSON in the API's camelCase (``adGroupAd.ad.id``, ``metrics.costMicros``); 64-bit numbers as text;
  proto3 leaves a zero metric out, so the connector writes the metrics it asked for back as ``0``, and gives each
  row its identity as one value, ``rowKey`` (the day, ad group and ad), so a day read again updates its row
  (``with_zeros``).
* **Errors**: 401 is a token Google refused; 403 a project or account without access; 429 the project's daily
  operations spent. A check lists the accounts the sign-in reaches.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.state import value_at
from dcs_connector_sdk.types import ResolvedConfig

API = "v26"
CUSTOMER = re.compile(r"([0-9]{3})-?([0-9]{3})-?([0-9]{4})")
LOOKBACK = timedelta(days=30)
FIRST_SYNC = timedelta(days=365)
METRICS = ("impressions", "clicks", "costMicros", "conversions", "conversionsValue")
ROW_KEY = ("segments.date", "adGroup.id", "adGroupAd.ad.id")
GAQL = (
    "SELECT segments.date, customer.id, customer.currency_code, campaign.id, campaign.name, ad_group.id, "
    "ad_group.name, ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.status, metrics.impressions, metrics.clicks, "
    "metrics.cost_micros, metrics.conversions, metrics.conversions_value FROM ad_group_ad "
    "WHERE segments.date BETWEEN '{start}' AND '{end}' ORDER BY segments.date"
)


def customer_id(value: Any) -> str | None:
    """A Google Ads customer ID as the API takes it: ten digits, dashes dropped."""
    found = CUSTOMER.fullmatch(str(value or "").strip())
    return "".join(found.groups()) if found else None


def with_zeros(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """The row with every metric the query asked for (proto3 JSON leaves a zero out) and its identity, ``rowKey``:
    the day, ad group and ad, which a template keys on."""
    metrics = record.get("metrics")
    present = dict(metrics) if isinstance(metrics, Mapping) else {}
    key = "~".join(str(value_at(record, path) or "") for path in ROW_KEY)
    return {**record, "metrics": {**dict.fromkeys(METRICS, "0"), **present}, "rowKey": key}


def query_for(start: str | None, end: str) -> Mapping[str, Any]:
    """The search's body: the days from the cursor (else a year back) to the sync's day, both inclusive."""
    last = date.fromisoformat(end)
    first = start or (last - FIRST_SYNC).isoformat()
    return {"query": GAQL.format(start=first, end=last.isoformat())}


class GoogleAds(RestConnector):
    id = "google_ads"
    version = "1.0.0"
    BASE_URL = "https://googleads.googleapis.com"
    CHECK = (f"/{API}/customers:listAccessibleCustomers", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "ad_performance": RestStream(
            f"/{API}/customers/{{customer}}/googleAds:search",
            "results",
            {"type": "cursor", "cursor_path": "nextPageToken", "cursor_body_path": "pageToken"},
            cursor_kind="datetime",
            param_format="date",
            method="POST",
            body=query_for,
            transform=with_zeros,
            lookback=LOOKBACK,
            absent_is_empty=True,  # a page with no rows has no results key
        ),
    }

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """The stream at the account the settings name."""
        account = customer_id(cfg.settings.get("customer_id"))
        if account is None:
            raise ConnectorError("invalid_settings")
        rest = self.STREAMS[name]
        return replace(rest, path=rest.path.replace("{customer}", account))

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        out = {"Authorization": f"Bearer {cfg.credentials.get('access_token', '')}"}
        manager = customer_id(cfg.settings.get("login_customer_id"))
        if manager is not None:
            out["login-customer-id"] = manager
        return out

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        if customer_id(cfg.settings.get("customer_id")) is None:
            errors.append("/settings/customer_id: a Google Ads customer ID (ten digits)")
        return errors
