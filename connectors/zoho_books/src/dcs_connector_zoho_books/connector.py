"""Zoho Books (P4-T7f, ADR-0134): invoices, contacts, customer payments, bills, items, the chart of accounts and credit
notes.

What the connector relies on, from Zoho Books' API v3 reference (the synthetic cassettes name its pages):

* **Signing in**: Zoho's OAuth (``oauth_providers/zoho.yaml``, ADR-0130): the account's data centre is regional, and
  its API address is the sign-in's ``api_domain`` (``BASE_FROM``), under ``/books/v3``. The token goes as
  ``Authorization: Zoho-oauthtoken <token>``, never in a parameter.
* **The organisation**: every request names one (``organization_id``). ``stream_for`` reads ``GET /organizations`` and
  takes the one the owner names (``organization_id``), else the default organisation, else the only one; a check
  lists them.
* **Lists** (``GET /books/v3/<list>``): ``{"code", "message", "<list>": [...], "page_context": {...}}``, 200 a
  page, by ``page`` while ``page_context.has_more_page`` is true.
* **Read whole**: the reference reads a filter by last change on the chart of accounts only, so every stream is read
  whole on every sync, which a small business's books allow within Zoho's 100 requests a minute; the loader keeps
  one row per record (ADR-0134 §2).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

PAGES: dict[str, Any] = {
    "type": "page_number",
    "base_page": 1,
    "page_param": "page",
    "total_path": None,
    "has_more_path": "page_context.has_more_page",
}
ORG = re.compile(r"[0-9]{1,24}")
# Each stream: its list's path and the key its records are under.
LISTS: dict[str, tuple[str, str]] = {
    "invoices": ("invoices", "invoices"),
    "contacts": ("contacts", "contacts"),
    "customer_payments": ("customerpayments", "customerpayments"),
    "bills": ("bills", "bills"),
    "items": ("items", "items"),
    "chart_of_accounts": ("chartofaccounts", "chartofaccounts"),
    "credit_notes": ("creditnotes", "creditnotes"),
}


def _list(name: str) -> RestStream:
    path, key = LISTS[name]
    return RestStream(f"/books/v3/{path}", key, PAGES, params={"per_page": "200"})


class _ZohoToken(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Zoho-oauthtoken {self.token}"
        return r

    def __repr__(self) -> str:
        return "_ZohoToken(...)"


class ZohoBooks(RestConnector):
    id = "zoho_books"
    version = "1.0.0"
    BASE_URL = "https://www.zohoapis.com"  # the US data centre's; a source's own is the sign-in's api_domain
    BASE_FROM = "api_domain"
    START_SETTING = None
    CHECK = ("/books/v3/organizations", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {name: _list(name) for name in LISTS}

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _ZohoToken(str(cfg.credentials["access_token"]))

    def organization(self, cfg: ResolvedConfig) -> str:
        """The organisation to read: the one the owner names, else the default, else the only one."""
        doc = self.call(cfg, "GET", "/books/v3/organizations").json()
        orgs = doc.get("organizations") if isinstance(doc, Mapping) else None
        if not isinstance(orgs, list):
            raise ValueError("organisations not where the API documents them")
        orgs = [o for o in orgs if isinstance(o, Mapping)]
        wanted = str(cfg.settings.get("organization_id") or "").strip()
        if wanted:
            chosen = [o for o in orgs if str(o.get("organization_id")) == wanted]
        else:
            default = [o for o in orgs if o.get("is_default_org") is True]
            chosen = default or orgs
        if not chosen:
            raise ConnectorError("not_found")
        if len(chosen) > 1:
            raise ConnectorError("invalid_settings")
        org = str(chosen[0].get("organization_id"))
        if ORG.fullmatch(org) is None:
            raise ValueError("an organisation ID that is not digits")
        return org

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        rest = self.STREAMS[name]
        return dataclasses.replace(rest, params={**rest.params, "organization_id": self.organization(cfg)})
