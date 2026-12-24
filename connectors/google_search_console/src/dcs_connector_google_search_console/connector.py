"""Google Search Console (P4-T7k, ADR-0141): a site's search performance by day, query, page, country and device.

What the connector relies on, from Google's developer documentation (the synthetic cassettes name it):

* **Aggregated, the top rows**: Search Console answers rows of clicks, impressions, click-through rate and average
  position by the dimensions asked; it keeps 16 months, at most 50,000 rows a day per search type, and leaves out
  anonymised queries. The stream says so wherever streams are listed.
* **Signing in**: Google's OAuth through the ``google`` provider (``webmasters.readonly``).
* **One query** (``POST /webmasters/v3/sites/<site>/searchAnalytics/query``, the site's URL encoded in the path: a
  URL-prefix property ``https://www.example.com/`` or a domain property ``sc-domain:example.com``): web search, final
  data, by ``date``, ``query``, ``page``, ``country`` and ``device``, 25,000 rows a page, the next at ``startRow``
  while a page is full (``RowPages``). Rows come as positional ``keys``; the connector names them and writes the row's
  identity (``rowKey``) and the two-letter code of its country (``countryCode``; ``countries``, ADR-0165).
* **Increments by day, with a lookback**: final data arrives two to three days late, so every read starts 3 days
  before the cursor (ADR-0138 §1); a first sync 16 months back, all Google keeps.
* **Errors**: 401 a token Google refused, 403 a site the sign-in cannot read, 429 a quota. A check lists the sites.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, ClassVar
from urllib.parse import quote

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_google_search_console.countries import COUNTRIES
from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

SITE = re.compile(r"sc-domain:[a-z0-9.-]+\.[a-z]{2,}|https?://[^\s/?#]+(/[^\s?#]*)?/")
DIMENSIONS = ("date", "query", "page", "country", "device")
METRICS = ("clicks", "impressions", "ctr", "position")
ROWS = 25000
LOOKBACK = timedelta(days=3)
FIRST_SYNC = timedelta(days=486)  # 16 months


def query_body(start: str | None, end: str) -> Mapping[str, Any]:
    """The days from the cursor (else 16 months back) to the sync's day, both inclusive (Pacific days)."""
    last = date.fromisoformat(end)
    first = start or (last - FIRST_SYNC).isoformat()
    return {
        "startDate": first,
        "endDate": last.isoformat(),
        "dimensions": list(DIMENSIONS),
        "type": "web",
        "dataState": "final",
        "rowLimit": ROWS,
        "startRow": 0,
    }


class RowPages(BasePaginator):
    """The next page at ``startRow`` while a page is full."""

    def __init__(self) -> None:
        super().__init__()
        self.start = 0

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        if len(data or []) < ROWS:
            self._has_next_page = False
        else:
            self.start += ROWS

    def update_request(self, request: Any) -> None:
        request.json = {**request.json, "startRow": self.start}


def named_row(row: Mapping[str, Any]) -> Mapping[str, Any]:
    """A row as DCS keeps it: its keys by name, its metrics (zero when left out), its country's two-letter code (none
    when Google does not know the country) and its identity (``rowKey``)."""
    keys = row.get("keys")
    if not isinstance(keys, list) or len(keys) != len(DIMENSIONS):
        raise ValueError("a row that is not the query asked for")
    named = {d: str(k) for d, k in zip(DIMENSIONS, keys, strict=True)}
    metrics = {m: row.get(m, 0) for m in METRICS}
    country = COUNTRIES.get(named["country"].lower())
    return {**named, **metrics, "countryCode": country, "rowKey": "~".join(named[d] for d in DIMENSIONS)}


class GoogleSearchConsole(RestConnector):
    id = "google_search_console"
    version = "1.1.0"
    BASE_URL = "https://www.googleapis.com"
    START_SETTING = None
    CHECK = ("/webmasters/v3/sites", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "search_performance": RestStream(
            "/webmasters/v3/sites/{site}/searchAnalytics/query",
            "rows",
            RowPages,
            cursor_kind="datetime",
            param_format="date",
            method="POST",
            body=query_body,
            transform=named_row,
            lookback=LOOKBACK,
            absent_is_empty=True,  # no rows: no rows key
        ),
    }

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """The query for the site the settings name, its URL encoded in the path."""
        site = str(cfg.settings.get("site_url") or "").strip()
        if SITE.fullmatch(site) is None:
            raise ConnectorError("invalid_settings")
        rest = self.STREAMS[name]
        return replace(rest, path=rest.path.replace("{site}", quote(site, safe="")))

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('access_token', '')}"}
