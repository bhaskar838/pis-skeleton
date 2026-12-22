"""Freshsales (P4-T7d, ADR-0131): contacts, accounts, deals and sales activities.

What the connector relies on, from the Freshworks CRM API reference (the synthetic cassettes name it):

* **Signing in**: the user's API key, as ``Authorization: Token token=<key>``, at the account's own address, its
  bundle alias (``<account>.myfreshworks.com``, under Profile Settings, API Settings), which the owner types and the
  connector checks (``base_for``). A check reads the contacts' list views (``GET /api/contacts/filters``).
* **Lists** are read through a list view: contacts, accounts and deals by ``GET /api/<entity>/view/<view ID>``, the
  view being the one Freshsales names ``All Contacts``, ``All Accounts`` or ``All Deals`` (``stream_for`` asks
  ``GET /api/<entity>/filters`` first; an account without it fails the stream, ``not_found``). Sales activities are
  one list (``GET /api/sales_activities``). Pages are numbered from 1, 25 records each, until an empty page.
* **Read whole**: the reference names no filter by last change for lists, so every stream is read whole on every
  sync, which a small business's CRM allows within Freshsales' 1,000 requests an hour; the loader keeps one row per
  record (ADR-0131 §2).

A contact's e-mail addresses are a list: Bronze keeps them as a child table (``contacts.emails``), which the rules
and the reviewer map.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

PAGES: dict[str, Any] = {"type": "page_number", "base_page": 1, "page_param": "page", "total_path": None}
ALIAS = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.(myfreshworks|freshworks)\.com")
# The streams read through a list view: the entity, and the name of the view that holds every record.
VIEWS: dict[str, tuple[str, str]] = {
    "contacts": ("contacts", "All Contacts"),
    "sales_accounts": ("sales_accounts", "All Accounts"),
    "deals": ("deals", "All Deals"),
}


class _Token(requests.auth.AuthBase):
    def __init__(self, key: str) -> None:
        self.key = key

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Token token={self.key}"
        return r

    def __repr__(self) -> str:
        return "_Token(...)"


class Freshsales(RestConnector):
    id = "freshsales"
    version = "1.0.0"
    BASE_URL = "https://myfreshworks.com/crm/sales"  # an account's own is its bundle alias
    START_SETTING = None
    CHECK = ("/api/contacts/filters", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        **{
            name: RestStream(f"/api/{entity}/view/{{view}}", name, PAGES)
            for name, (entity, _) in VIEWS.items()
        },
        "sales_activities": RestStream("/api/sales_activities", "sales_activities", PAGES),
    }

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """The account's address from its bundle alias (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        alias = cfg.settings.get("bundle_alias")
        if not isinstance(alias, str) or ALIAS.fullmatch(alias) is None:
            raise ConnectorError("invalid_settings")
        return f"https://{alias}/crm/sales"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Token(str(cfg.credentials["api_key"]))

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """A viewed stream reads the view that holds every record, found by its name."""
        rest = self.STREAMS[name]
        if name not in VIEWS:
            return rest
        entity, wanted = VIEWS[name]
        doc = self.call(cfg, "GET", f"/api/{entity}/filters").json()
        filters = doc.get("filters") if isinstance(doc, Mapping) else None
        if not isinstance(filters, list):
            raise ValueError("no list views where the API documents them")
        found = [f["id"] for f in filters if isinstance(f, Mapping) and f.get("name") == wanted]
        if len(found) != 1 or not isinstance(found[0], int) or isinstance(found[0], bool):
            raise ConnectorError("not_found")
        return dataclasses.replace(rest, path=rest.path.replace("{view}", str(found[0])))
