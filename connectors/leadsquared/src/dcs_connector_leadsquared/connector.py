"""LeadSquared (P4-T7d, ADR-0131): leads, the activities posted on them, and users.

What the connector relies on, from LeadSquared's API documentation (the synthetic cassettes name each page):

* **Signing in**: the account's access and secret keys, in the ``x-LSQ-AccessKey`` and ``x-LSQ-SecretKey`` headers
  (never the query string, where a log could keep them), at the account's region's API host, which the owner picks
  from LeadSquared's list (``api_host``; ``base_for`` refuses any other). A check reads the users.
* **Leads changed in a range** (``POST /v2/LeadManagement.svc/Leads.RecentlyModified``): the range's ``FromDate``
  (the cursor; from 2000 on a first sync) and ``ToDate`` (the sync's start), in UTC as ``YYYY-MM-DD HH:MM:SS``; the
  columns a template reads (``Include_CSV``); oldest change first (``Sorting`` by ``ModifiedOn``); 1,000 a page by
  ``Paging.PageIndex`` until an empty page. Each lead comes as a list of ``{Attribute, Value}`` pairs, which the
  stream turns into an object (``transform``); the page as received goes to landing. The cursor is ``ModifiedOn``.
* **Activities changed in a range** (``POST /v2/ProspectActivity.svc/RetrieveRecentlyModified``): the same range and
  order, 100 a page. An activity's ``Data`` and ``Fields`` are lists: Bronze keeps them as child tables.
* **Users** (``GET /v2/UserManagement.svc/Users.Get``): one answer, read whole.

Opportunities (an administrator's advanced search, with no range) and tasks (asked owner by owner) are a later
version's (ADR-0131 §3).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

import requests

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

HOSTS = (
    "api.leadsquared.com",  # Singapore
    "api-us11.leadsquared.com",
    "api-in21.leadsquared.com",  # India, Mumbai
    "api-in22.leadsquared.com",  # India, Hyderabad
    "api-me61.leadsquared.com",
    "api-ir31.leadsquared.com",
    "api-ca12.leadsquared.com",
)
EARLIEST = "2000-01-01 00:00:00"  # a first sync's range starts before any LeadSquared account
LEAD_FIELDS = ("ProspectID", "FirstName", "LastName", "EmailAddress", "Phone", "Mobile", "Company", "JobTitle",
               "Source", "ProspectStage", "OwnerId", "CreatedOn", "ModifiedOn")  # fmt: skip
LEAD_PAGE = 1000
ACTIVITY_PAGE = 100


def lsq_time(value: str | None) -> str:
    """An ISO 8601 UTC moment (``2026-01-05T04:30:00Z``) as LeadSquared takes it, to the second; ``None``: the
    earliest."""
    if value is None:
        return EARLIEST
    return value[:19].replace("T", " ")


# Pages by number in the body, until an empty one (the answer's RecordCount counts records, not pages).
PAGED: dict[str, Any] = {"type": "page_number", "base_page": 1, "page_body_path": "Paging.PageIndex",
                         "total_path": None}  # fmt: skip


def lead_body(start: str | None, end: str) -> Mapping[str, Any]:
    return {
        "Parameter": {"FromDate": lsq_time(start), "ToDate": lsq_time(end)},
        "Columns": {"Include_CSV": ",".join(LEAD_FIELDS)},
        "Paging": {"PageIndex": 1, "PageSize": LEAD_PAGE},
        "Sorting": {"ColumnName": "ModifiedOn", "Direction": "0"},
    }


def activity_body(start: str | None, end: str) -> Mapping[str, Any]:
    return {
        "Parameter": {"FromDate": lsq_time(start), "ToDate": lsq_time(end)},
        "Paging": {"PageIndex": 1, "PageSize": ACTIVITY_PAGE},
        "Sorting": {"ColumnName": "ModifiedOn", "Direction": "0"},
    }


def lead_record(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    """A lead's ``{Attribute, Value}`` pairs as one object."""
    pairs = raw.get("LeadPropertyList")
    if not isinstance(pairs, list) or not all(isinstance(p, Mapping) and isinstance(p.get("Attribute"), str)
                                              for p in pairs):  # fmt: skip
        raise ValueError("a lead that is not a list of attributes")
    return {p["Attribute"]: p.get("Value") for p in pairs}


class _Keys(requests.auth.AuthBase):
    def __init__(self, access: str, secret: str) -> None:
        self.access, self.secret = access, secret

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["x-LSQ-AccessKey"] = self.access
        r.headers["x-LSQ-SecretKey"] = self.secret
        return r

    def __repr__(self) -> str:
        return "_Keys(...)"


class LeadSquared(RestConnector):
    id = "leadsquared"
    version = "1.0.0"
    BASE_URL = "https://api.leadsquared.com"  # an account's own is its region's API host
    START_SETTING = None  # a CRM's whole history matters: every stream reads from the beginning
    CHECK = ("/v2/UserManagement.svc/Users.Get", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "leads": RestStream(
            "/v2/LeadManagement.svc/Leads.RecentlyModified",
            "Leads",
            PAGED,
            cursor_kind="datetime",
            param_format="iso",
            method="POST",
            body=lead_body,
            transform=lead_record,
        ),
        "activities": RestStream(
            "/v2/ProspectActivity.svc/RetrieveRecentlyModified",
            "ProspectActivities",
            PAGED,
            cursor_kind="datetime",
            param_format="iso",
            method="POST",
            body=activity_body,
        ),
        "users": RestStream("/v2/UserManagement.svc/Users.Get", None, "single_page"),
    }

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """The account's region's API host, one of LeadSquared's (the simulator's when the deployment sets one)."""
        if cfg.base_url:
            return cfg.base_url
        host = cfg.settings.get("api_host")
        if host not in HOSTS:
            raise ConnectorError("invalid_settings")
        return f"https://{host}"

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Keys(str(cfg.credentials["access_key"]), str(cfg.credentials["secret_key"]))
