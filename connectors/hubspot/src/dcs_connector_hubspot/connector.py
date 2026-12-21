"""HubSpot (P4-T7b, ADR-0124), the OAuth reference connector: the CRM's contacts, companies, deals, deal pipelines,
owners, products, line items, tickets, and its engagements (calls, e-mails, meetings, notes and tasks).

What the connector relies on, from HubSpot's API reference (the synthetic cassettes name the page of each stream):

* **Signing in**: OAuth (``oauth_providers/hubspot.yaml``), the access token as a bearer token. A check reads the
  account's details, which every token may read whatever streams it was granted.
* **CRM objects** come back as ``{"id", "properties": {...}, "createdAt", "updatedAt", "archived"}``; every property
  value is a string, and only the properties a read names come back, so each stream names the ones its template
  reads and no more (an e-mail's or a note's body never: their metadata is the activity).
* **Increments**: the CRM search (``POST /crm/v3/objects/<object>/search``) filters by the last-modified property
  (``lastmodifieddate`` for contacts, ``hs_lastmodifieddate`` for the rest; epoch milliseconds, inclusive) and sorts
  by it, oldest first, 200 a page, the next page's ``after`` in the body. The cursor is ``updatedAt``, the same
  instant. A search pages no further than 10,000 results: the read stops after 50 pages and the next sync goes on
  from the cursor, so a first sync of a large account takes several syncs (``page_cap_reached``).
* **Read whole**: owners (``GET /crm/v3/owners``, paged by ``after``) and the deal pipelines with their stages
  (``GET /crm/v3/pipelines/deals``, one answer), which HubSpot filters by nothing.

Two limits, both in ADR-0124 §4: a record not yet read whose place in a search moves while a sync reads (another
record changed under it) can be passed over until the stream's next full refresh; and more than 10,000 records changed
at one instant (a bulk import) hold the stream at that instant, each sync logging ``page_cap_reached``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig

SEARCH_LIMIT = 200  # HubSpot's largest search page
SEARCH_PAGES = 50  # 10,000 results: a search refuses to page further
AFTER: dict[str, Any] = {"type": "cursor", "cursor_path": "paging.next.after", "cursor_body_path": "after"}

# Each searched stream: its CRM object, its last-modified property and the properties it reads.
SEARCHED: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "contacts": (
        "contacts",
        "lastmodifieddate",
        ("firstname", "lastname", "email", "phone", "jobtitle", "company", "lifecyclestage", "hs_lead_status",
         "hubspot_owner_id", "createdate", "lastmodifieddate"),
    ),
    "companies": (
        "companies",
        "hs_lastmodifieddate",
        ("name", "domain", "website", "phone", "industry", "country", "city", "lifecyclestage", "type",
         "hubspot_owner_id", "createdate", "hs_lastmodifieddate"),
    ),
    "deals": (
        "deals",
        "hs_lastmodifieddate",
        ("dealname", "amount", "deal_currency_code", "pipeline", "dealstage", "closedate", "hs_is_closed",
         "hs_is_closed_won", "hs_deal_stage_probability", "closed_lost_reason", "hubspot_owner_id", "createdate",
         "hs_lastmodifieddate"),
    ),
    "products": (
        "products",
        "hs_lastmodifieddate",
        ("name", "hs_sku", "price", "hs_cost_of_goods_sold", "hs_product_type", "hs_recurring_billing_period",
         "createdate", "hs_lastmodifieddate"),
    ),
    "line_items": (
        "line_items",
        "hs_lastmodifieddate",
        ("name", "hs_product_id", "hs_sku", "quantity", "price", "amount", "createdate", "hs_lastmodifieddate"),
    ),
    "tickets": (
        "tickets",
        "hs_lastmodifieddate",
        ("subject", "hs_pipeline", "hs_pipeline_stage", "hs_ticket_priority", "hs_ticket_category", "source_type",
         "hubspot_owner_id", "createdate", "hs_lastmodifieddate", "closed_date",
         "hs_first_agent_message_sent_at"),
    ),
    "calls": (
        "calls",
        "hs_lastmodifieddate",
        ("hs_timestamp", "hs_call_title", "hs_call_direction", "hs_call_duration", "hs_call_status",
         "hubspot_owner_id", "hs_lastmodifieddate"),
    ),
    "emails": (
        "emails",
        "hs_lastmodifieddate",
        ("hs_timestamp", "hs_email_subject", "hs_email_direction", "hs_email_status", "hubspot_owner_id",
         "hs_lastmodifieddate"),
    ),
    "meetings": (
        "meetings",
        "hs_lastmodifieddate",
        ("hs_timestamp", "hs_meeting_title", "hs_meeting_start_time", "hs_meeting_end_time", "hs_meeting_outcome",
         "hubspot_owner_id", "hs_lastmodifieddate"),
    ),
    "notes": ("notes", "hs_lastmodifieddate", ("hs_timestamp", "hubspot_owner_id", "hs_lastmodifieddate")),
    "tasks": (
        "tasks",
        "hs_lastmodifieddate",
        ("hs_timestamp", "hs_task_subject", "hs_task_status", "hs_task_priority", "hs_task_type",
         "hubspot_owner_id", "hs_lastmodifieddate"),
    ),
}  # fmt: skip


def search_body(modified: str, properties: Sequence[str]) -> Any:
    """The search's body from the stream's start (epoch milliseconds; ``None``: from the beginning): oldest change
    first, so a read that stops at the cap goes on from its cursor next time."""

    def body(start: str | None, end: str) -> Mapping[str, Any]:
        doc: dict[str, Any] = {
            "sorts": [{"propertyName": modified, "direction": "ASCENDING"}],
            "properties": list(properties),
            "limit": SEARCH_LIMIT,
        }
        if start is not None:
            doc["filterGroups"] = [
                {"filters": [{"propertyName": modified, "operator": "GTE", "value": start}]}
            ]
        return doc

    return body


def _searched(name: str) -> RestStream:
    object_type, modified, properties = SEARCHED[name]
    return RestStream(
        f"/crm/v3/objects/{object_type}/search",
        "results",
        AFTER,
        cursor_kind="datetime",
        param_format="unix_ms",
        method="POST",
        body=search_body(modified, properties),
        max_pages=SEARCH_PAGES,
    )


class _Bearer(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.token}"
        return r

    def __repr__(self) -> str:
        return "_Bearer(...)"


class HubSpot(RestConnector):
    id = "hubspot"
    version = "1.0.0"
    BASE_URL = "https://api.hubapi.com"
    START_SETTING = None  # a CRM's whole history matters: every stream reads from the beginning
    CHECK = ("/account-info/v3/details", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        **{name: _searched(name) for name in ("contacts", "companies", "deals")},
        "pipelines": RestStream("/crm/v3/pipelines/deals", "results", "single_page"),
        "owners": RestStream(
            "/crm/v3/owners",
            "results",
            {"type": "cursor", "cursor_path": "paging.next.after", "cursor_param": "after"},
            params={"limit": "100", "archived": "false"},
        ),
        **{
            name: _searched(name)
            for name in ("products", "line_items", "tickets", "calls", "emails", "meetings", "notes", "tasks")
        },
    }

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Bearer(str(cfg.credentials["access_token"]))
