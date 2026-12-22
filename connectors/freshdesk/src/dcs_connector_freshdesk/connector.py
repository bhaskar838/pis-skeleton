"""Freshdesk (P4-T7m, ADR-0143): a helpdesk's tickets through its API v2.

What the connector relies on, from Freshdesk's API documentation (the synthetic cassettes name it):

* **Where and who**: the helpdesk's own address, ``https://<domain>.freshdesk.com`` (the ``domain`` setting), and an
  API key as Basic auth's user name with ``X`` as the password. A check reads the agent the key belongs to.
* **Tickets** (``GET /api/v2/tickets``): changed since the cursor (``updated_since``), oldest change first
  (``order_by=updated_at``, ``order_type=asc``), 100 a page, the next at the ``Link`` header's ``rel="next"``. Without
  ``updated_since`` Freshdesk lists only the last 30 days' tickets, so a first sync sends one too: ``start_date``,
  else two years back. Freshdesk discourages paging past 500 pages (50,000 tickets) in one list. The cursor is
  ``updated_at``.
* **Values**: status, priority and source are numbers (status 2 open, 3 pending, 4 resolved, 5 closed, more for a
  helpdesk's own statuses); times are RFC 3339 in UTC.
* **Errors**: ``{"description", "errors": [{"field", "message", "code"}]}``; 401 a key Freshdesk refused, 403 a key
  without access, 429 with ``Retry-After`` (each plan's per-minute limit, the ticket list's own lower).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, ClassVar

import requests
from requests.auth import HTTPBasicAuth

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
FIRST_SYNC = timedelta(days=730)


def tickets_since(start: str | None, end: str) -> Mapping[str, str]:
    """``updated_since`` from the cursor, else two years before the sync: Freshdesk's own default is 30 days."""
    if start is not None:
        return {"updated_since": start}
    first = datetime.fromisoformat(end.replace("Z", "+00:00")) - FIRST_SYNC
    return {"updated_since": first.isoformat().replace("+00:00", "Z")}


class Freshdesk(RestConnector):
    id = "freshdesk"
    version = "1.0.0"
    BASE_URL = "https://freshdesk.com"  # a source's own is its helpdesk's address
    CHECK = ("/api/v2/agents/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "tickets": RestStream(
            "/api/v2/tickets",
            None,
            "header_link",
            params={"order_by": "updated_at", "order_type": "asc", "per_page": "100"},
            cursor_kind="datetime",
            param_format="iso",
            query=tickets_since,
        ),
    }

    @classmethod
    def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
        """The helpdesk's address (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        domain = str(cfg.settings.get("domain") or "").strip().lower()
        if DOMAIN.fullmatch(domain) is None:
            raise ConnectorError("invalid_settings")
        return f"https://{domain}.freshdesk.com"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return HTTPBasicAuth(str(cfg.credentials.get("api_key", "")), "X")
