"""Xero (P4-T7e, ADR-0133): sales invoices, bills, sales credit notes, payments, contacts, accounts and users.

What the connector relies on, from Xero's own OpenAPI files on GitHub (``xero_accounting.yaml``,
``xero-identity.yaml``) and its Python SDK's README, since Xero's pages render only in a browser; the synthetic
cassettes name them:

* **Signing in**: OAuth (``oauth_providers/xero.yaml``), the access token as a bearer token. The organisation is the
  one the owner connected: ``GET /Connections`` lists the tenants the sign-in reaches, and every accounting request
  names it in the ``xero-tenant-id`` header (``stream_for``). One organisation is taken as it is; with several, the
  owner names one (``organisation``), else the stream fails (``invalid_settings``); none fails it (``not_found``). A
  check lists the connections.
* **Lists** (``GET /api.xro/2.0/<Resource>``): ``{"<Resource>": [...]}``, by ``page`` from 1 until an empty one
  (invoices 100 a page). Sales invoices and bills are one resource told apart by ``where`` (``Type=="ACCREC"``,
  ``Type=="ACCPAY"``), as are sales credit notes. Changes since the cursor by ``If-Modified-Since``; the cursor is
  ``UpdatedDateUTC``.
* **Dates** come as Microsoft JSON dates (``/Date(1518685950940+0000)/``): each record's are written as ISO 8601 in
  UTC (``iso_dates``), so Bronze and the templates read instants; the page as received goes to landing.

An invoice's line items and a contact's addresses and phones are lists: Bronze keeps them as child tables. Items,
bank transactions, journals and reports are a later version's (ADR-0133 §5).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

PAGES: dict[str, Any] = {"type": "page_number", "base_page": 1, "page_param": "page", "total_path": None}
MS_DATE = re.compile(r"/Date\((-?\d{1,15})([+-]\d{4})?\)/")


def iso_dates(value: Any) -> Any:
    """Every Microsoft JSON date in a record, at any depth, as ISO 8601 in UTC; everything else as it came."""
    if isinstance(value, str):
        found = MS_DATE.fullmatch(value)
        if found is None:
            return value
        return datetime.fromtimestamp(int(found.group(1)) / 1000, tz=UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, Mapping):
        return {k: iso_dates(v) for k, v in value.items()}
    if isinstance(value, list):
        return [iso_dates(v) for v in value]
    return value


def _list(resource: str, where: str | None = None, *, paged: bool = True) -> RestStream:
    return RestStream(
        f"/api.xro/2.0/{resource}",
        resource,
        PAGES if paged else "single_page",
        params={"where": where} if where else {},
        cursor_kind="datetime",
        param_format="iso",
        transform=iso_dates,
    )


class _Bearer(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.token}"
        return r

    def __repr__(self) -> str:
        return "_Bearer(...)"


class Xero(RestConnector):
    id = "xero"
    version = "1.0.0"
    BASE_URL = "https://api.xero.com"
    START_SETTING = None  # the books' whole history matters: every stream reads from the beginning
    CHECK = ("/Connections", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "invoices": _list("Invoices", 'Type=="ACCREC"'),
        "bills": _list("Invoices", 'Type=="ACCPAY"'),
        "credit_notes": _list("CreditNotes", 'Type=="ACCRECCREDIT"'),
        "payments": _list("Payments"),
        "contacts": _list("Contacts"),
        "accounts": _list("Accounts", paged=False),
        "users": _list("Users", paged=False),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Bearer(str(cfg.credentials["access_token"]))

    def tenant(self, cfg: ResolvedConfig) -> str:
        """The organisation the sign-in connected, by ``GET /Connections``; the owner's ``organisation`` picks one of
        several."""
        found = self.call(cfg, "GET", "/Connections").json()
        if not isinstance(found, list):
            raise ValueError("connections not as the API documents them")
        orgs = [c for c in found if isinstance(c, Mapping) and c.get("tenantType") == "ORGANISATION"]
        wanted = str(cfg.settings.get("organisation") or "").strip().lower()
        if wanted:
            orgs = [c for c in orgs if str(c.get("tenantName", "")).strip().lower() == wanted]
        if not orgs:
            raise ConnectorError("not_found")
        if len(orgs) > 1:
            raise ConnectorError("invalid_settings")
        tenant = orgs[0].get("tenantId")
        if not isinstance(tenant, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", tenant):
            raise ValueError("a tenant ID that is not a UUID")
        return tenant

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """The stream with the organisation's header, and ``If-Modified-Since`` from the cursor."""
        tenant = self.tenant(cfg)

        def headers(start: str | None, end: str) -> Mapping[str, str]:
            return {"xero-tenant-id": tenant, **({"If-Modified-Since": start} if start else {})}

        return dataclasses.replace(self.STREAMS[name], request_headers=headers)
