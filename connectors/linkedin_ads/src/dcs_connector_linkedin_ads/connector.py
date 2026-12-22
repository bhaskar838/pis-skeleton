"""LinkedIn Ads (P4-T7j3, ADR-0140): each ad's (creative's) daily analytics through the Marketing API.

What the connector relies on, from LinkedIn's Marketing API documentation (the synthetic cassettes name it; LinkedIn
approves DCS's app for the Advertising API before any call, so nothing is recorded, P4-Q3):

* **Signing in**: three-legged OAuth through the ``linkedin`` provider (``r_ads``, ``r_ads_reporting``); the token as a
  bearer token; every request names the API version (``Linkedin-Version: 202611``) and Rest.li 2.0.
* **Analytics** (``GET /rest/adAnalytics?q=analytics``): ``pivot=CREATIVE`` and ``timeGranularity=DAILY`` for one
  ad account (``accounts=List(urn%3Ali%3AsponsoredAccount%3A<id>)``), so one element per ad per day, with
  impressions, clicks, landing page clicks, cost in the account's currency and website conversions. Rest.li's query
  syntax (``dateRange=(start:(year:…,month:…,day:…),end:(…))``) keeps its parentheses, colons and commas unencoded,
  so ``AnalyticsWindows`` writes the query into the address itself. The endpoint does not page and answers at most
  15,000 elements, so the range is read 30 days a request.
* **Increments by day, with a lookback**: from 30 days before the cursor (ADR-0138 §1) to the sync's day; a first
  sync a year back. The connector writes each element's day (``date``) from its ``dateRange``, its ad
  (``creative``) from ``pivotValues``, the account's currency (read once a sync from ``/rest/adAccounts/<id>``) and
  its identity (``rowKey``: day and ad).
* **Errors**: 401 a token LinkedIn refused, 403 an app or member without access, 429 a throttle.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, ClassVar
from urllib.parse import quote

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

VERSION = "202611"
ACCOUNT = re.compile(r"(?:urn:li:sponsoredAccount:)?([0-9]{4,20})")
FIELDS = "dateRange,pivotValues,impressions,clicks,landingPageClicks,costInLocalCurrency,externalWebsiteConversions"
METRICS = ("impressions", "clicks", "landingPageClicks", "costInLocalCurrency", "externalWebsiteConversions")
WINDOW = timedelta(days=30)
LOOKBACK = timedelta(days=30)
FIRST_SYNC = timedelta(days=365)


def account_id(value: Any) -> str | None:
    found = ACCOUNT.fullmatch(str(value or "").strip())
    return found.group(1) if found else None


def _day(d: date) -> str:
    return f"(year:{d.year},month:{d.month},day:{d.day})"


def analytics_query(account: str, first: date, last: date) -> str:
    """Rest.li's query for one window: its structure unencoded, the account's URN encoded inside ``List(...)``."""
    urn = quote(f"urn:li:sponsoredAccount:{account}", safe="")
    return (
        f"q=analytics&pivot=CREATIVE&timeGranularity=DAILY&dateRange=(start:{_day(first)},end:{_day(last)})"
        f"&accounts=List({urn})&fields={FIELDS}"
    )


def range_for(start: str | None, end: str) -> Mapping[str, str]:
    """The whole range: from the cursor (else a year back) to the sync's day. ``AnalyticsWindows`` takes it apart."""
    last = date.fromisoformat(end)
    return {"from": start or (last - FIRST_SYNC).isoformat(), "until": last.isoformat()}


class AnalyticsWindows(BasePaginator):
    """The range 30 days a request, each request's query written into its address (Rest.li's syntax)."""

    def __init__(self, account: str = "") -> None:
        super().__init__()
        self.account = account
        self.first = self.last = self.until = date.min

    def _write(self, request: Any) -> None:
        base = str(request.url).split("?", 1)[0]
        request.url = f"{base}?{analytics_query(self.account, self.first, self.last)}"

    def init_request(self, request: Any) -> None:
        self.first = date.fromisoformat(str(request.params.pop("from")))
        self.until = date.fromisoformat(str(request.params.pop("until")))
        self.last = min(self.first + WINDOW, self.until)
        self._write(request)

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        if self.last < self.until:
            self.first = self.last + timedelta(days=1)
            self.last = min(self.first + WINDOW, self.until)
        else:
            self._has_next_page = False

    def update_request(self, request: Any) -> None:
        self._write(request)


def element_row(currency: str) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """An element as DCS keeps it: its day, its ad, the account's currency, a zero for a metric left out, its key."""

    def keep(element: Mapping[str, Any]) -> Mapping[str, Any]:
        start = (element.get("dateRange") or {}).get("start") or {}
        try:
            day = date(int(start["year"]), int(start["month"]), int(start["day"])).isoformat()
        except (KeyError, TypeError, ValueError):
            raise ValueError("an element without its day") from None
        pivots = element.get("pivotValues")
        creative = str(pivots[0]) if isinstance(pivots, list) and pivots else ""
        zeros = {m: 0 for m in METRICS if element.get(m) is None}
        return {**element, **zeros, "date": day, "creative": creative, "currency": currency,
                "rowKey": f"{day}~{creative}"}  # fmt: skip

    return keep


class LinkedInAds(RestConnector):
    id = "linkedin_ads"
    version = "1.0.0"
    BASE_URL = "https://api.linkedin.com"
    START_SETTING = None
    CHECK = ("/rest/adAccounts/{account}", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "creative_analytics": RestStream(
            "/rest/adAnalytics",
            "elements",
            AnalyticsWindows,
            cursor_kind="datetime",
            param_format="date",
            query=range_for,
            lookback=LOOKBACK,
        ),
    }

    def _account(self, cfg: ResolvedConfig) -> str:
        found = account_id(cfg.settings.get("ad_account_id"))
        if found is None:
            raise ConnectorError("invalid_settings")
        return found

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """The stream for the account the settings name, with the account's currency on every element."""
        account = self._account(cfg)
        found = self.call(cfg, "GET", f"/rest/adAccounts/{account}").json()
        currency = found.get("currency") if isinstance(found, Mapping) else None
        if not isinstance(currency, str) or not currency:
            raise ValueError("an ad account without its currency")
        rest = self.STREAMS[name]
        return replace(rest, paginator=lambda: AnalyticsWindows(account), transform=element_row(currency))

    def check_request(self, cfg: ResolvedConfig) -> tuple[str, Mapping[str, str]]:
        path, params = self.CHECK
        return path.replace("{account}", self._account(cfg)), params

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {cfg.credentials.get('access_token', '')}",
            "Linkedin-Version": VERSION,
            "X-Restli-Protocol-Version": "2.0.0",
        }

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        if account_id(cfg.settings.get("ad_account_id")) is None:
            errors.append("/settings/ad_account_id: a LinkedIn ad account ID (its digits)")
        return errors
