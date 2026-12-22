"""Google Analytics 4 (P4-T7k, ADR-0141): a property's daily traffic through the Data API, aggregated.

What the connector relies on, from Google's developer documentation (the synthetic cassettes name it):

* **Aggregated, not events**: the Data API answers reports, rows of dimensions and metrics; it never gives a visit or
  an event (those only through GA4's BigQuery export). The stream says so wherever streams are listed.
* **Signing in**: Google's OAuth through the ``google`` provider (``analytics.readonly``); the token as a bearer token.
* **One report** (``POST /v1beta/properties/<id>:runReport``): per day, session source, medium, campaign and device
  category, the sessions, users, new users, views, engaged sessions, key events and total revenue. Rows come as
  positional ``dimensionValues`` and ``metricValues`` in the order asked; the connector names them. 10,000 rows a
  page, the next by ``offset`` while fewer than ``rowCount`` were read (``ReportPages``); rows of all zeros are left
  out (``keepEmptyRows`` false).
* **Increments by day, with a lookback**: Google processes a day for a day or two after it, so every read starts
  3 days before the cursor (ADR-0138 §1); a first sync from ``start_date``, else a year back.
* **The property's currency and day**: revenue is in the property's currency and days in its time zone; the connector
  reads the property once a sync (``GET https://analyticsadmin.googleapis.com/v1beta/properties/<id>``) and writes
  its currency on every row, with the row's identity (``rowKey``: day, source, medium, campaign, device).
* **Errors**: 401 a token Google refused, 403 a property the sign-in cannot read, 429 the property's tokens spent.
  A check reads the property's report metadata.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import REQUEST_TIMEOUT_S, ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

ADMIN_HOST = "https://analyticsadmin.googleapis.com"
PROPERTY = re.compile(r"(?:properties/)?([0-9]{4,20})")
DIMENSIONS = ("date", "sessionSource", "sessionMedium", "sessionCampaignName", "deviceCategory")
METRICS = (
    "sessions",
    "totalUsers",
    "newUsers",
    "screenPageViews",
    "engagedSessions",
    "keyEvents",
    "totalRevenue",
)
PAGE = 10000
LOOKBACK = timedelta(days=3)
FIRST_SYNC = timedelta(days=365)


def property_id(value: Any) -> str | None:
    found = PROPERTY.fullmatch(str(value or "").strip())
    return found.group(1) if found else None


def report_body(start: str | None, end: str) -> Mapping[str, Any]:
    """The report: the days from the cursor (else a year back) to the sync's day, both inclusive."""
    last = date.fromisoformat(end)
    first = start or (last - FIRST_SYNC).isoformat()
    return {
        "dateRanges": [{"startDate": first, "endDate": last.isoformat()}],
        "dimensions": [{"name": d} for d in DIMENSIONS],
        "metrics": [{"name": m} for m in METRICS],
        "limit": PAGE,
        "offset": 0,
        "keepEmptyRows": False,
    }


class ReportPages(BasePaginator):
    """The next page at ``offset`` while fewer than ``rowCount`` rows were read."""

    def __init__(self) -> None:
        super().__init__()
        self.read = 0

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        doc = response.json()
        total = doc.get("rowCount") if isinstance(doc, Mapping) else None
        self.read += len(data or [])
        if not isinstance(total, int) or isinstance(total, bool) or not data or self.read >= total:
            self._has_next_page = False

    def update_request(self, request: Any) -> None:
        request.json = {**request.json, "offset": self.read}


def named_row(currency: str) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """A report row as DCS keeps it: its dimensions and metrics by name, its day ISO, the currency, its identity."""

    def keep(row: Mapping[str, Any]) -> Mapping[str, Any]:
        dims = [str((v or {}).get("value", "")) for v in row.get("dimensionValues") or []]
        mets = [str((v or {}).get("value", "0")) for v in row.get("metricValues") or []]
        if (
            len(dims) != len(DIMENSIONS)
            or len(mets) != len(METRICS)
            or not re.fullmatch(r"[0-9]{8}", dims[0])
        ):
            raise ValueError("a row that is not the report asked for")
        named = dict(zip(DIMENSIONS, dims, strict=True)) | dict(zip(METRICS, mets, strict=True))
        named["date"] = f"{dims[0][:4]}-{dims[0][4:6]}-{dims[0][6:]}"
        return {**named, "currency": currency, "rowKey": "~".join([named["date"], *dims[1:]])}

    return keep


class GoogleAnalytics4(RestConnector):
    id = "google_analytics_4"
    version = "1.0.0"
    BASE_URL = "https://analyticsdata.googleapis.com"
    HOSTS = ("analyticsadmin.googleapis.com",)
    CHECK = ("/v1beta/properties/{property}/metadata", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "traffic_daily": RestStream(
            "/v1beta/properties/{property}:runReport",
            "rows",
            ReportPages,
            cursor_kind="datetime",
            param_format="date",
            method="POST",
            body=report_body,
            lookback=LOOKBACK,
            absent_is_empty=True,  # a report with no rows has no rows key
        ),
    }

    def _property(self, cfg: ResolvedConfig) -> str:
        found = property_id(cfg.settings.get("property_id"))
        if found is None:
            raise ConnectorError("invalid_settings")
        return found

    def _currency(self, cfg: ResolvedConfig, prop: str) -> str:
        """The property's currency, from the Admin API (another host the egress guard allows: ``HOSTS``); at the
        vendor simulator, the same path under its address, so one cassette serves both."""
        url = f"{cfg.base_url or ADMIN_HOST}/v1beta/properties/{prop}"
        response = self.session.get(url, headers=self.headers(cfg), timeout=REQUEST_TIMEOUT_S)
        if response.status_code >= 400:
            raise ConnectorError(self.reason_for(response), status=response.status_code)
        found = response.json()
        currency = found.get("currencyCode") if isinstance(found, Mapping) else None
        if not isinstance(currency, str) or not currency:
            raise ValueError("a property without its currency")
        return currency

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """The report for the property the settings name, its currency on every row."""
        prop = self._property(cfg)
        rest = self.STREAMS[name]
        return replace(
            rest, path=rest.path.replace("{property}", prop), transform=named_row(self._currency(cfg, prop))
        )

    def check_request(self, cfg: ResolvedConfig) -> tuple[str, Mapping[str, str]]:
        path, params = self.CHECK
        return path.replace("{property}", self._property(cfg)), params

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('access_token', '')}"}

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        if property_id(cfg.settings.get("property_id")) is None:
            errors.append("/settings/property_id: a GA4 property ID (its digits)")
        return errors
