"""Helpers for a connector's tests: cassettes built in code, a replaying session, a read's events sorted out.

A connector's own tests replay its cassettes on the session it reads with in production (dlt's, with retries), so a
429 or a 5xx in a cassette is retried as the vendor's would be::

    session, replay = replay_session(load(CASSETTES / "payments.json"))
    out = collect(Razorpay(session).read(cfg, [StreamSelection("payments")], {}))
    assert replay.unplayed() == [] and out.records["payments"][0]["id"] == "pay_1"
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import requests

from dcs_connector_sdk.cassette import CASSETTE_VERSION, Cassette, ReplayAdapter, parse
from dcs_connector_sdk.rest import default_session
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import Event, LogEvent, Page, RecordBatch, StateCheckpoint


def interaction(
    path: str,
    query: Mapping[str, str] | None = None,
    *,
    method: str = "GET",
    status: int = 200,
    json: Any = None,
    body: str | None = None,
    headers: Mapping[str, str] | None = None,
    request_headers: Mapping[str, str] | None = None,
    request_json: Any = None,
    repeat: bool = False,
) -> dict[str, Any]:
    """One interaction as a cassette file holds it. Without ``json`` or ``body`` the answer is ``{}``;
    ``request_json``: the request's JSON body it answers (a search's page)."""
    request: dict[str, Any] = {"method": method, "path": path, "query": dict(query or {})}
    if request_headers:
        request["headers"] = dict(request_headers)
    if request_json is not None:
        request["json"] = request_json
    response: dict[str, Any] = {"status": status}
    if headers:
        response["headers"] = dict(headers)
    if body is not None:
        response["body"] = body
    elif status != 204:
        response["json"] = {} if json is None else json
    return {"request": request, "response": response, "repeat": repeat}


def cassette(
    connector: str, *interactions: dict[str, Any], reference: str = "https://example.com/api"
) -> Cassette:
    """A synthetic cassette (P4-Q1) from interactions built in code."""
    return parse(
        {
            "cassette_version": CASSETTE_VERSION,
            "connector": connector,
            "synthetic": True,
            "reference": reference,
            "interactions": list(interactions),
        }
    )


def replay_session(*cassettes: Cassette, attempts: int = 2) -> tuple[requests.Session, ReplayAdapter]:
    """dlt's retrying session (``attempts`` tries, no waiting unless a cassette says ``Retry-After``), answering
    from the cassettes, and the adapter that does (its ``calls`` and ``unplayed``)."""
    session = default_session(max_attempts=attempts, backoff=0, max_delay_s=0)
    replay = ReplayAdapter(*cassettes)
    session.mount("https://", replay)
    session.mount("http://", replay)
    return session, replay


@dataclass
class Collected:
    records: dict[str, list[Mapping[str, Any]]] = field(default_factory=dict)
    pages: dict[str, list[Page]] = field(default_factory=dict)
    states: dict[str, StreamState] = field(default_factory=dict)
    logs: list[LogEvent] = field(default_factory=list)
    order: list[str] = field(default_factory=list)  # "batch:<stream>", "state:<stream>", "log:<code>"


def collect(events: Iterable[Event]) -> Collected:
    """A read's events by kind and stream, and the order they came in."""
    out = Collected()
    for event in events:
        if isinstance(event, RecordBatch):
            out.records.setdefault(event.stream, []).extend(event.records)
            if event.page is not None:
                out.pages.setdefault(event.stream, []).append(event.page)
            out.order.append(f"batch:{event.stream}")
        elif isinstance(event, StateCheckpoint):
            out.states[event.stream] = event.state
            out.order.append(f"state:{event.stream}")
        else:
            out.logs.append(event)
            out.order.append(f"log:{event.code}")
    return out
