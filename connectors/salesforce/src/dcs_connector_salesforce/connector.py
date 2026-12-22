"""Salesforce (P4-T7c, ADR-0130): accounts, contacts, leads, opportunities, products, users and cases by the REST API's
query, and tasks and events, an org's biggest objects, by the Bulk API 2.0.

What the connector relies on, from Salesforce's REST API and Bulk API 2.0 developer guides (the synthetic cassettes
name the guide of each stream):

* **Signing in**: OAuth (``oauth_providers/salesforce.yaml``), the access token as a bearer token. Each org has its
  own API address: the token answer names it (``instance_url``), which DCS keeps (only an https address on
  salesforce.com or force.com) and every request goes to (``BASE_FROM``). An org's edition must allow the API
  (Enterprise, Unlimited, Performance and Developer; Professional with the add-on): the catalog says so, and an org
  without it answers ``API_DISABLED_FOR_ORG``, a refusal like any other. A check reads the org's limits
  (``GET /services/data/v68.0/limits``).
* **Fields**: each stream names, in SOQL, the standard fields its template reads (custom fields are a later
  version's), with ``SystemModstamp``, the cursor: the last change by anyone, Salesforce's processes included.
* **The REST query** (``GET .../query?q=<SOQL>``) answers ``{"totalSize", "done", "records"}`` with
  ``nextRecordsUrl`` until done: a path from the API's root, resolved against the address the query went to
  (``NextRecords``, which keeps a simulator's prefix and refuses an address anywhere else). Records come oldest change
  first (``ORDER BY SystemModstamp``), from the cursor (``WHERE SystemModstamp >= ...``, to the second).
* **The Bulk API 2.0** for tasks and events: a query job (``POST .../jobs/query``), polled until ``JobComplete``
  (``Failed`` or ``Aborted``: the stream fails), then its results as CSV, 50,000 records a set, the next by the
  ``Sforce-Locator`` header until it is ``null``. The SOQL has no ``ORDER BY``, which would stop Salesforce splitting
  the query: the cursor is the newest ``SystemModstamp`` read, whatever the order. Every CSV value is text and an
  empty field is a null, so Bronze holds the same columns a REST read gives (without ``attributes``).

A record deleted in Salesforce stays in DCS as last read: deleted records (``queryAll``, ``IsDeleted``) are a later
version's (ADR-0130 §6).
"""

from __future__ import annotations

import csv
import io
import re
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from typing import Any, ClassVar

import requests
from dlt.sources.helpers.rest_client.paginators import JSONLinkPaginator

from dcs_connector_sdk.rest import (
    REQUEST_TIMEOUT_S,
    ConnectorError,
    RestConnector,
    RestStream,
    closing_events,
)
from dcs_connector_sdk.state import CursorTracker, StreamState
from dcs_connector_sdk.types import (
    Event,
    LogEvent,
    Page,
    RecordBatch,
    ResolvedConfig,
    StreamSelection,
)
from dcs_contracts.connector_spec import Stream

API = "/services/data/v68.0"
BULK = ("tasks", "events")
BULK_SET = "50000"  # records in each set of a job's results
POLL_S = 5.0
POLLS = 720  # an hour of polling, then the stream fails: a job that slow is Salesforce's to look at
FRACTION = re.compile(r"\.\d+")

# Each stream: its object and the fields it reads (SystemModstamp, the cursor, in every one).
OBJECTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "accounts": ("Account", ("Id", "Name", "Type", "Industry", "AccountNumber", "Phone", "Website", "BillingCity",
                             "BillingCountry", "NumberOfEmployees", "OwnerId", "ParentId", "CreatedDate",
                             "LastModifiedDate", "SystemModstamp")),
    "contacts": ("Contact", ("Id", "AccountId", "FirstName", "LastName", "Name", "Email", "Phone", "MobilePhone",
                             "Title", "Department", "LeadSource", "OwnerId", "CreatedDate", "LastModifiedDate",
                             "SystemModstamp")),
    "leads": ("Lead", ("Id", "FirstName", "LastName", "Name", "Company", "Email", "Phone", "Title", "Status",
                       "LeadSource", "Industry", "IsConverted", "ConvertedDate", "OwnerId", "CreatedDate",
                       "LastModifiedDate", "SystemModstamp")),
    "opportunities": ("Opportunity", ("Id", "Name", "AccountId", "Amount", "StageName", "Probability", "CloseDate",
                                      "Type", "LeadSource", "IsClosed", "IsWon", "ForecastCategory", "OwnerId",
                                      "CreatedDate", "LastModifiedDate", "SystemModstamp")),
    "products": ("Product2", ("Id", "Name", "ProductCode", "Family", "IsActive", "CreatedDate", "LastModifiedDate",
                              "SystemModstamp")),
    "users": ("User", ("Id", "Name", "FirstName", "LastName", "Email", "Title", "Department", "IsActive",
                       "ManagerId", "CreatedDate", "LastModifiedDate", "SystemModstamp")),
    "cases": ("Case", ("Id", "CaseNumber", "Subject", "Status", "Priority", "Origin", "Type", "Reason", "IsClosed",
                       "ClosedDate", "AccountId", "ContactId", "OwnerId", "CreatedDate", "LastModifiedDate",
                       "SystemModstamp")),
    "tasks": ("Task", ("Id", "Subject", "Status", "Priority", "ActivityDate", "TaskSubtype", "CallType",
                       "CallDurationInSeconds", "IsClosed", "WhoId", "WhatId", "OwnerId", "CreatedDate",
                       "LastModifiedDate", "SystemModstamp")),
    "events": ("Event", ("Id", "Subject", "StartDateTime", "EndDateTime", "DurationInMinutes", "IsAllDayEvent",
                         "Location", "WhoId", "WhatId", "OwnerId", "CreatedDate", "LastModifiedDate",
                         "SystemModstamp")),
}  # fmt: skip


def soql(stream: str, start: str | None, *, ordered: bool) -> str:
    """The stream's query from its start (ISO 8601 in UTC; ``None``: from the beginning), floored to the second:
    the cursor drops what it read before."""
    kind, fields = OBJECTS[stream]
    where = f" WHERE SystemModstamp >= {FRACTION.sub('', start)}" if start is not None else ""
    return f"SELECT {', '.join(fields)} FROM {kind}{where}" + (
        " ORDER BY SystemModstamp ASC" if ordered else ""
    )


class NextRecords(JSONLinkPaginator):
    """``nextRecordsUrl``: a path from the API's root, resolved against the address the query went to (so a
    simulator's prefix stays); a next page anywhere else is refused, never asked for."""

    def __init__(self) -> None:
        super().__init__(next_url_path="nextRecordsUrl")

    def update_request(self, request: Any) -> None:
        if self._next_reference is not None:
            if not str(self._next_reference).startswith(API + "/query/"):
                raise ValueError("a next page outside the query resource")
            url = str(request.url)
            self._next_reference = url[: url.index(API + "/")] + str(self._next_reference)
        super().update_request(request)


def _queried(stream: str) -> RestStream:
    return RestStream(
        f"{API}/query",
        "records",
        NextRecords,
        cursor_kind="datetime",
        param_format="iso",
        query=lambda start, end: {"q": soql(stream, start, ordered=True)},
    )


class _Bearer(requests.auth.AuthBase):
    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"Bearer {self.token}"
        return r

    def __repr__(self) -> str:
        return "_Bearer(...)"


class Salesforce(RestConnector):
    id = "salesforce"
    version = "1.0.0"
    BASE_URL = "https://login.salesforce.com"  # an org's own address is its sign-in's instance_url
    BASE_FROM = "instance_url"
    START_SETTING = None  # a CRM's whole history matters: every stream reads from the beginning
    CHECK = (f"{API}/limits", {})
    STREAMS: ClassVar[Mapping[str, RestStream]] = {name: _queried(name) for name in OBJECTS}

    def __init__(
        self,
        session: requests.Session | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(session, clock=clock)
        self.sleep = sleep

    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase:
        return _Bearer(str(cfg.credentials["access_token"]))

    def _read_stream(
        self,
        cfg: ResolvedConfig,
        stream: Stream,
        selection: StreamSelection,
        state: Mapping[str, StreamState],
        started: datetime,
    ) -> Iterator[Event]:
        if stream["name"] not in BULK:
            yield from super()._read_stream(cfg, stream, selection, state, started)
            return
        name = stream["name"]
        try:
            yield from self._bulk(cfg, stream, selection, state, started)
        except ConnectorError as exc:
            raise ConnectorError(exc.reason, stream=name, status=exc.status) from None
        except (requests.ConnectionError, requests.Timeout):
            raise ConnectorError("unreachable", stream=name) from None
        except (ValueError, KeyError, csv.Error):  # an answer that is not what the guide documents
            raise ConnectorError("vendor_error", stream=name) from None

    # -- the Bulk API 2.0 -------------------------------------------------------------------------------------------
    def _call(self, cfg: ResolvedConfig, method: str, path: str, **kw: Any) -> requests.Response:
        headers = {**self.headers(cfg), **kw.pop("headers", {})}
        response = self.session.request(
            method,
            self._url(cfg, path),
            auth=self.auth(cfg),
            headers=headers,
            timeout=REQUEST_TIMEOUT_S,
            **kw,
        )
        if response.status_code >= 400:
            raise ConnectorError(self.reason_for(response), status=response.status_code)
        return response

    def _bulk(
        self,
        cfg: ResolvedConfig,
        stream: Stream,
        selection: StreamSelection,
        state: Mapping[str, StreamState],
        started: datetime,
    ) -> Iterator[Event]:
        name, rest = stream["name"], self.STREAMS[stream["name"]]
        start = StreamState() if selection.full_refresh else state.get(name, StreamState())
        if rest.cursor_kind is None or stream["cursor_field"] is None:
            raise ValueError("a Bulk API stream reads by its cursor")
        tracker = CursorTracker(rest.cursor_kind, stream["cursor_field"], stream["primary_key"], start)
        begin, _ = self._bounds(cfg, rest, start, started)
        job = self._call(
            cfg,
            "POST",
            f"{API}/jobs/query",
            json={"operation": "query", "query": soql(name, begin, ordered=False)},
        ).json()
        job_id = str(job["id"])
        if not re.fullmatch(r"[A-Za-z0-9]{15,18}", job_id):
            raise ValueError("not a job ID")
        for polled in range(POLLS):
            if polled:  # the first poll comes at once: a small job is often done
                self.sleep(POLL_S)
            status = self._call(cfg, "GET", f"{API}/jobs/query/{job_id}").json()["state"]
            if status == "JobComplete":
                break
            if status in ("Failed", "Aborted"):
                raise ConnectorError("vendor_error")
        else:
            yield LogEvent("warning", "bulk_job_too_slow", name)
            raise ConnectorError("vendor_error")
        params = {"maxRecords": BULK_SET}
        sequence = 0
        while True:
            response = self._call(
                cfg,
                "GET",
                f"{API}/jobs/query/{job_id}/results",
                params=params,
                headers={"Accept": "text/csv"},
            )
            sequence += 1
            rows = [
                {k: (v if v != "" else None) for k, v in row.items()}
                for row in csv.DictReader(io.StringIO(response.content.decode("utf-8")))
            ]
            kept = [(i, r) for i, r in enumerate(rows) if tracker.admit(r)]
            yield RecordBatch(
                name,
                tuple(r for _, r in kept),
                Page(
                    name,
                    sequence,
                    response.status_code,
                    response.headers.get("Content-Type", ""),
                    response.content,
                ),
                tuple(i for i, _ in kept),
            )
            locator = response.headers.get("Sforce-Locator", "null")
            if locator == "null":
                break
            params = {"maxRecords": BULK_SET, "locator": locator}
        yield from closing_events(name, tracker)
