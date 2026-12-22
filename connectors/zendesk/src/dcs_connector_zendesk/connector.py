"""Zendesk (P4-T7m, ADR-0143): a Support account's tickets through the incremental export.

What the connector relies on, from Zendesk's API reference (the synthetic cassettes name it):

* **Where and who**: the account's own address, ``https://<subdomain>.zendesk.com`` (the ``subdomain`` setting), and an
  agent's e-mail with an API token as Basic auth (``<email>/token`` and the token). A check reads the signed-in user.
* **Tickets** (``GET /api/v2/incremental/tickets/cursor``): every ticket changed since ``start_time`` (Unix seconds,
  at least a minute in the past: the cursor, else ``start_date``, else two years back), 1,000 a page; the next page by
  ``cursor`` (``after_cursor``) until ``end_of_stream``, and only the first request names ``start_time``
  (``ExportPages``). Deleted tickets come too, with ``status`` ``deleted``. The cursor is ``updated_at``.
* **Rate**: the incremental exports allow 10 requests a minute (30 with the High Volume add-on); 429 with
  ``Retry-After``.
* **Errors**: ``{"error", "description"}``; 401 a token Zendesk refused, 403 an agent without access.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator
from requests.auth import HTTPBasicAuth

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

SUBDOMAIN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
FIRST_SYNC = timedelta(days=730)
SETTLE = timedelta(minutes=1)


def export_start(start: str | None, end: str) -> Mapping[str, str]:
    """``start_time`` in Unix seconds: the cursor (else two years before the sync), never within the last minute
    before the sync (both bounds arrive as Unix seconds)."""
    until = int(end) - int(SETTLE.total_seconds())
    begin = int(start) if start is not None else until - int(FIRST_SYNC.total_seconds())
    return {"start_time": str(min(begin, until))}


class ExportPages(BasePaginator):
    """The export's cursor: the next page by ``cursor`` (and no ``start_time``) until ``end_of_stream``."""

    def __init__(self) -> None:
        super().__init__()
        self.cursor: str | None = None

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        doc = response.json()
        after = doc.get("after_cursor") if isinstance(doc, Mapping) else None
        if doc.get("end_of_stream") is True or not isinstance(after, str) or not after:
            self._has_next_page = False
        else:
            self.cursor = after

    def update_request(self, request: Any) -> None:
        request.params.pop("start_time", None)
        request.params["cursor"] = self.cursor


class Zendesk(RestConnector):
    id = "zendesk"
    version = "1.0.0"
    BASE_URL = "https://zendesk.com"  # a source's own is its account's address
    CHECK = ("/api/v2/users/me", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "tickets": RestStream(
            "/api/v2/incremental/tickets/cursor",
            "tickets",
            ExportPages,
            params={"per_page": "1000"},
            cursor_kind="datetime",
            param_format="unix",
            query=export_start,
        ),
    }

    @classmethod
    def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
        """The account's address (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        subdomain = str(cfg.settings.get("subdomain") or "").strip().lower()
        if SUBDOMAIN.fullmatch(subdomain) is None:
            raise ConnectorError("invalid_settings")
        return f"https://{subdomain}.zendesk.com"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return HTTPBasicAuth(
            f"{cfg.credentials.get('email', '')}/token", str(cfg.credentials.get("api_token", ""))
        )
