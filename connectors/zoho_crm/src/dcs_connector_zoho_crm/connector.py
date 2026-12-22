"""Zoho CRM (P4-T7c, ADR-0130): leads, contacts, accounts, deals, products, tasks, calls, events and the users records
are assigned to.

What the connector relies on, from Zoho CRM's API v8 reference (the synthetic cassettes name the page of each stream):

* **Signing in**: OAuth (``oauth_providers/zoho.yaml``). Each account lives in one of Zoho's data centres: the
  sign-in's token answer names its API address (``api_domain``, ``https://www.zohoapis.<region>``), which DCS keeps
  and every request goes to (``BASE_FROM``). The access token goes as ``Authorization: Zoho-oauthtoken <token>``.
  A check reads the signed-in user (``GET /crm/v8/users?type=CurrentUser``).
* **Records** (``GET /crm/v8/<Module>``) come back under ``data``, 200 a page, only the fields a read names
  (``fields``, at most 50), with ``id``; a lookup (an owner, a deal's account) is ``{"name", "id"}``. Each stream
  names the fields its template reads and no more (never a description or a note).
* **Increments**: records sorted by ``Modified_Time``, oldest first, changed since the cursor (the
  ``If-Modified-Since`` header, ISO 8601 with an offset); the next page by ``page_token`` (``info.next_page_token``,
  which goes past page numbers' 2,000 records). The cursor is ``Modified_Time``. Zoho does not say what it answers
  when nothing changed: an answer without content (204 or 304) ends the stream with its cursor kept.
* **Read whole**: the users (``GET /crm/v8/users?type=AllUsers``), paged by number until ``info.more_records`` is
  false.

A record deleted in Zoho stays in DCS as last read: deleted records are a separate API this connector does not read
yet (ADR-0130 §6).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

PER_PAGE = "200"  # Zoho's largest page
PAGE_TOKEN: dict[str, Any] = {
    "type": "cursor",
    "cursor_path": "info.next_page_token",
    "cursor_param": "page_token",
}

# Each module's stream: its API name and the fields it reads (Modified_Time, the cursor, in every one).
MODULES: dict[str, tuple[str, tuple[str, ...]]] = {
    "leads": ("Leads", ("First_Name", "Last_Name", "Full_Name", "Email", "Phone", "Mobile", "Company",
                        "Designation", "Industry", "Lead_Source", "Lead_Status", "Owner", "Created_Time",
                        "Modified_Time")),
    "contacts": ("Contacts", ("First_Name", "Last_Name", "Full_Name", "Email", "Phone", "Mobile", "Title",
                              "Department", "Account_Name", "Lead_Source", "Owner", "Created_Time",
                              "Modified_Time")),
    "accounts": ("Accounts", ("Account_Name", "Account_Type", "Industry", "Phone", "Website", "Billing_City",
                              "Billing_Country", "Employees", "Owner", "Created_Time", "Modified_Time")),
    "deals": ("Deals", ("Deal_Name", "Amount", "Stage", "Probability", "Closing_Date", "Account_Name",
                        "Contact_Name", "Type", "Lead_Source", "Owner", "Created_Time", "Modified_Time")),
    "products": ("Products", ("Product_Name", "Product_Code", "Product_Category", "Unit_Price", "Product_Active",
                              "Owner", "Created_Time", "Modified_Time")),
    "tasks": ("Tasks", ("Subject", "Status", "Priority", "Due_Date", "Closed_Time", "What_Id", "Who_Id", "Owner",
                        "Created_Time", "Modified_Time")),
    "calls": ("Calls", ("Subject", "Call_Type", "Call_Start_Time", "Call_Duration", "Call_Result", "What_Id",
                        "Who_Id", "Owner", "Created_Time", "Modified_Time")),
    "events": ("Events", ("Event_Title", "Start_DateTime", "End_DateTime", "Venue", "All_day", "What_Id", "Owner",
                          "Created_Time", "Modified_Time")),
}  # fmt: skip


def since(start: str | None, end: str) -> Mapping[str, str]:
    """``If-Modified-Since`` from the stream's start, with the offset Zoho's reference shows (``+00:00``, not ``Z``);
    none from the beginning."""
    if start is None:
        return {}
    return {"If-Modified-Since": start.removesuffix("Z") + "+00:00" if start.endswith("Z") else start}


def _module(name: str) -> RestStream:
    module, fields = MODULES[name]
    return RestStream(
        f"/crm/v8/{module}",
        "data",
        PAGE_TOKEN,
        params={
            "fields": ",".join(fields),
            "per_page": PER_PAGE,
            "sort_by": "Modified_Time",
            "sort_order": "asc",
        },
        cursor_kind="datetime",
        param_format="iso",
        request_headers=since,
    )


class _ZohoToken(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Zoho-oauthtoken {self.token}"
        return r

    def __repr__(self) -> str:
        return "_ZohoToken(...)"


class ZohoCrm(RestConnector):
    id = "zoho_crm"
    version = "1.0.0"
    BASE_URL = "https://www.zohoapis.com"  # the US data centre's; a source's own is the sign-in's api_domain
    BASE_FROM = "api_domain"
    START_SETTING = None  # a CRM's whole history matters: every stream reads from the beginning
    CHECK = ("/crm/v8/users", {"type": "CurrentUser"})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        **{name: _module(name) for name in MODULES},
        "users": RestStream(
            "/crm/v8/users",
            "users",
            {
                "type": "page_number",
                "base_page": 1,
                "page_param": "page",
                "total_path": None,
                "has_more_path": "info.more_records",
            },
            params={"type": "AllUsers", "per_page": PER_PAGE},
        ),
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _ZohoToken(str(cfg.credentials["access_token"]))
