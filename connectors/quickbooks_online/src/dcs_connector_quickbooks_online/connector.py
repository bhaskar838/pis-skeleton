"""QuickBooks Online (P4-T7e, ADR-0133): customers, vendors, invoices, bills, payments, items, accounts, credit memos.

What the connector relies on, from Intuit's own sources (the OpenID discovery document, the OAuth client and the
sample app on GitHub, and the V3 Java SDK's data definitions and query builder), since Intuit's developer pages render
only in a browser; the synthetic cassettes name them:

* **Signing in**: OAuth (``oauth_providers/intuit.yaml``), the access token as a bearer token. The callback names the
  company the owner picked (``realmId``), which DCS keeps with the tokens; every request goes to that company,
  ``https://quickbooks.api.intuit.com/v3/company/<realmId>`` (``base_for``), with ``Accept: application/json``. A
  check reads the company's information (``GET .../companyinfo/<realmId>``).
* **The query** (``GET .../query?query=<statement>``): ``select * from <Entity>``, records changed since the cursor
  (``where MetaData.LastUpdatedTime >= '<instant>'``; Intuit marks the field filterable and sortable), oldest first
  (``orderby MetaData.LastUpdatedTime``), then ``STARTPOSITION`` (from 1) and ``MAXRESULTS``, as the SDK's
  ``QueryMessage`` writes them. Pages go on until one comes back empty (``QueryPages``), whatever page size the API
  keeps to. The answer is ``{"QueryResponse": {"<Entity>": [...]}, "time"}``; a query that finds nothing leaves the
  entity's key out, which is an empty page here (``absent_is_empty``).
* **Records** are the API's JSON: references as ``{"value", "name"}``, amounts as numbers, ``TxnDate`` and
  ``DueDate`` as dates, ``MetaData.CreateTime`` and ``MetaData.LastUpdatedTime`` (the cursor) as instants with an
  offset. A transaction's lines are a list: Bronze keeps them as a child table.

Sandbox companies, deleted records (Change Data Capture) and the reports API are a later version's (ADR-0133 §5).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import BasePaginator

from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import ConnectorSpec

PAGE = 500
REALM = re.compile(r"[0-9]{1,32}")
FRACTION = re.compile(r"\.\d+")
# Each stream: the entity it queries.
ENTITIES: dict[str, str] = {
    "customers": "Customer",
    "vendors": "Vendor",
    "invoices": "Invoice",
    "bills": "Bill",
    "payments": "Payment",
    "items": "Item",
    "accounts": "Account",
    "credit_memos": "CreditMemo",
}


def statement(entity: str, start: str | None) -> str:
    """The query, without its page: from the start (ISO 8601 in UTC, to the second) when there is one."""
    where = ""
    if start is not None:
        moment = (
            FRACTION.sub("", start).removesuffix("Z") + "+00:00"
            if start.endswith("Z")
            else FRACTION.sub("", start)
        )
        where = f" where MetaData.LastUpdatedTime >= '{moment}'"
    return f"select * from {entity}{where} orderby MetaData.LastUpdatedTime"


class QueryPages(BasePaginator):
    """The query's pages: ``STARTPOSITION`` and ``MAXRESULTS`` written into the statement, the next page after the
    records this one gave, until a page gives none."""

    def __init__(self) -> None:
        super().__init__()
        self.position = 1
        self.base = ""

    def _write(self, request: Any) -> None:
        request.params["query"] = f"{self.base} STARTPOSITION {self.position} MAXRESULTS {PAGE}"

    def init_request(self, request: Any) -> None:
        self.base = str(request.params["query"])
        self._write(request)

    def update_state(self, response: requests.Response, data: list[Any] | None = None) -> None:
        if not data:
            self._has_next_page = False
        else:
            self.position += len(data)

    def update_request(self, request: Any) -> None:
        self._write(request)


def _queried(stream: str) -> RestStream:
    entity = ENTITIES[stream]
    return RestStream(
        "/query",
        f"QueryResponse.{entity}",
        QueryPages,
        cursor_kind="datetime",
        param_format="iso",
        query=lambda start, end: {"query": statement(entity, start)},
        absent_is_empty=True,
    )


class _Bearer(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.token}"
        return r

    def __repr__(self) -> str:
        return "_Bearer(...)"


class QuickBooksOnline(RestConnector):
    id = "quickbooks_online"
    version = "1.0.0"
    BASE_URL = "https://quickbooks.api.intuit.com"
    START_SETTING = None  # the books' whole history matters: every stream reads from the beginning
    CHECK = ("/companyinfo", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {name: _queried(name) for name in ENTITIES}

    @classmethod
    def realm(cls, cfg: ResolvedConfig) -> str:
        """The company the sign-in named, as DCS kept it: digits only, since it goes into every path."""
        realm = cfg.credentials.get("realmId")
        if not isinstance(realm, str) or REALM.fullmatch(realm) is None:
            raise ConnectorError("invalid_settings")
        return realm

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """The company's address: ``/v3/company/<realmId>`` on Intuit's host (or the simulator's)."""
        return f"{(cfg.base_url or cls.BASE_URL).rstrip('/')}/v3/company/{cls.realm(cfg)}"

    def check_request(self, cfg: ResolvedConfig) -> tuple[str, Mapping[str, str]]:
        return f"/companyinfo/{self.realm(cfg)}", {}

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Accept": "application/json"}

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Bearer(str(cfg.credentials["access_token"]))
