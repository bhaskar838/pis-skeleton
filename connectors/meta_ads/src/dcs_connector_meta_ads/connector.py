"""Meta Ads (P4-T7j2, ADR-0139): each ad's daily insights through the Marketing API.

What the connector relies on, from Meta's developer documentation (the synthetic cassettes name it):

* **Signing in**: Facebook Login through the ``meta`` provider (``ads_read``); a long-lived user token, about 60 days,
  as a bearer token. Meta has no refresh tokens: the owner signs in again when it lapses.
* **One edge** (``GET /v25.0/act_<id>/insights``, Graph API v25.0): ``level=ad`` with ``time_increment=1``, so one
  row per ad per day, with its campaign and ad set, impressions, reach, clicks, spend in the account's currency and
  the actions and their values; ``time_range`` from the cursor to the sync's day; 500 a page, the next after
  ``paging.cursors.after`` while the answer has ``paging.next`` (``MetaPages``).
* **Increments by day, with a lookback**: Meta restates a day's results within its attribution window, so every read
  starts 28 days before the cursor (ADR-0138 §1). A first sync from ``start_date``, else a year back (Meta keeps 37
  months).
* **Values**: numbers as text; a row's results are a list of actions (``actions``, ``action_values``): the connector
  adds the purchases and their value (Meta's ``purchase``, every channel's together) as ``purchases`` and
  ``purchase_value``, writes the metrics it asked for back as ``0`` when Meta leaves one out, and keys the row by day
  and ad (``rowKey``). Days are the ad account's own time zone's.
* **Errors**: ``{"error": {"message", "type", "code", "error_subcode", "fbtrace_id"}}``, mostly with 400: code 190
  is a token Meta refused (read as 401); 4, 17, 32, 613, 80000 and 80004 are rate limits (read as 429, waiting as
  ``X-Business-Use-Case-Usage``'s ``estimated_time_to_regain_access`` says, else a minute); 10 and 200 to 299 are a
  permission (403). A check reads the ad account's name.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

GRAPH = "v25.0"
ACCOUNT = re.compile(r"(?:act_)?([0-9]{4,24})")
FIELDS = (
    "date_start,date_stop,account_id,account_currency,campaign_id,campaign_name,adset_id,adset_name,ad_id,ad_name,"
    "impressions,reach,clicks,spend,actions,action_values"
)
METRICS = ("impressions", "reach", "clicks", "spend")
PURCHASE = "purchase"
LOOKBACK = timedelta(days=28)
FIRST_SYNC = timedelta(days=365)
RATE_CODES = frozenset({4, 17, 32, 613, 80000, 80004})
MAX_WAIT_S = 3600


def account_id(value: Any) -> str | None:
    """An ad account as the Graph API names it: ``act_`` and its digits."""
    found = ACCOUNT.fullmatch(str(value or "").strip())
    return f"act_{found.group(1)}" if found else None


def insights_query(start: str | None, end: str) -> Mapping[str, str]:
    """The days from the cursor (else a year back) to the sync's day, both inclusive."""
    last = date.fromisoformat(end)
    first = start or (last - FIRST_SYNC).isoformat()
    return {"time_range": json.dumps({"since": first, "until": last.isoformat()}, separators=(",", ":"))}


def _total(actions: Any) -> str:
    """The value of the purchase actions in a row's list, as decimal text (``0`` when there are none)."""
    total = Decimal(0)
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, Mapping) and action.get("action_type") == PURCHASE:
            try:
                total += Decimal(str(action.get("value")))
            except InvalidOperation:
                continue
    return str(total)


def kept_row(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """The row with its metrics (zero when left out), its purchases and their value, and its identity (``rowKey``)."""
    zeros = {m: "0" for m in METRICS if record.get(m) is None}
    key = f"{record.get('date_start') or ''}~{record.get('ad_id') or ''}"
    return {
        **record,
        **zeros,
        "purchases": _total(record.get("actions")),
        "purchase_value": _total(record.get("action_values")),
        "rowKey": key,
    }


class MetaPages(BasePaginator):
    """The Graph API's cursor paging: after ``paging.cursors.after`` while the answer has ``paging.next``."""

    def __init__(self) -> None:
        super().__init__()
        self.after: str | None = None

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        paging = response.json().get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if paging.get("next") and isinstance(after, str) and after:
            self.after = after
        else:
            self._has_next_page = False

    def update_request(self, request: Any) -> None:
        request.params["after"] = self.after


def _wait_s(response: requests.Response) -> int:
    """Minutes until Meta lets the account in again (``X-Business-Use-Case-Usage``), as seconds; else a minute."""
    try:
        usage = json.loads(response.headers.get("X-Business-Use-Case-Usage") or "{}")
        minutes = max(
            float(entry.get("estimated_time_to_regain_access") or 0)
            for entries in usage.values()
            for entry in entries
        )
    except (ValueError, TypeError, AttributeError):
        return 60
    return min(MAX_WAIT_S, max(60, math.ceil(minutes * 60)))


def _error_code(response: requests.Response) -> int | None:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return None
    code = error.get("code") if isinstance(error, Mapping) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


class MetaAds(RestConnector):
    id = "meta_ads"
    version = "1.0.0"
    BASE_URL = "https://graph.facebook.com"
    CHECK = (f"/{GRAPH}/{{account}}", {"fields": "id,name,currency,timezone_name"})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "ad_insights": RestStream(
            f"/{GRAPH}/{{account}}/insights",
            "data",
            MetaPages,
            params={"level": "ad", "time_increment": "1", "fields": FIELDS, "limit": "500"},
            cursor_kind="datetime",
            param_format="date",
            query=insights_query,
            transform=kept_row,
            lookback=LOOKBACK,
        ),
    }

    def _account(self, cfg: ResolvedConfig) -> str:
        found = account_id(cfg.settings.get("ad_account_id"))
        if found is None:
            raise ConnectorError("invalid_settings")
        return found

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """The stream at the ad account the settings name."""
        rest = self.STREAMS[name]
        return replace(rest, path=rest.path.replace("{account}", self._account(cfg)))

    def check_request(self, cfg: ResolvedConfig) -> tuple[str, Mapping[str, str]]:
        path, params = self.CHECK
        return path.replace("{account}", self._account(cfg)), params

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('access_token', '')}"}

    def answer_status(self, response: requests.Response) -> int:
        """Meta answers a refused token and a rate limit with 400 (or 403) and a code: 190 is a 401; a rate limit a
        429 with ``Retry-After``; a permission code a 403."""
        if response.status_code not in (400, 403):
            return response.status_code
        code = _error_code(response)
        if code == 190:
            return 401
        if code in RATE_CODES:
            response.headers["Retry-After"] = str(_wait_s(response))
            return 429
        if code is not None and (code == 10 or 200 <= code <= 299):
            return 403
        return response.status_code

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        errors = super().settings_errors(cfg)
        if account_id(cfg.settings.get("ad_account_id")) is None:
            errors.append("/settings/ad_account_id: a Meta ad account ID (its digits, act_ allowed)")
        return errors
