"""Cassettes: a vendor's answers, kept as files, replayed in tests and by the vendor simulator (plan D10, ADR-0116).

CI never calls a vendor (§14.2). A cassette is JSON::

    {"cassette_version": 1, "connector": "razorpay", "synthetic": true,
     "reference": "https://razorpay.com/docs/api/...",          # where a synthetic cassette's shapes come from
     "interactions": [
       {"request": {"method": "GET", "path": "/v1/payments", "query": {"from": "0", "count": "100"},
                    "headers": {"Authorization": "Basic ..."},    # optional: only these headers must match
                    "json": {...}},                               # optional: the request's JSON body, exactly
        "response": {"status": 200, "headers": {"Content-Type": "application/json"}, "json": {...}},
        "repeat": false}]}                                        # true: may answer any number of times

A request plays the first interaction not yet played whose method and path are equal, whose query is the request's
query exactly (as text), whose headers are among the request's and, when it names one, whose JSON body is the
request's (a search API's pages differ only there); a repeating one plays every time. A request no
interaction answers is a ``CassetteMissError``: a test fails, and the simulator answers 501. ``synthetic`` cassettes are
written from the vendor's reference (P4-Q1) and say where; recorded ones replace them, with credentials scrubbed:
``scrub_errors`` finds a cassette whose requests carry anything but the fake credentials tests use. ``Recorder`` makes
a recording: a transport in front of the vendor that keeps each exchange with the fake credentials in place of the
real ones and the real texts it is given replaced (ADR-0136).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

CASSETTE_VERSION = 1
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
# The only credential values a cassette may hold: what tests and the simulator use. Anything else in a request header
# that signs in is a real credential that was not scrubbed.
FAKE_MARKERS = ("cassette", "Y2Fzc2V0dGU")  # "cassette", and its base64 inside Basic auth
AUTH_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "x-shopify-access-token",
        "cookie",
        "x-api-token",  # Pipedrive's API token (ADR-0130)
        "x-lsq-accesskey",  # LeadSquared's keys (ADR-0131)
        "x-lsq-secretkey",
        "x-amz-access-token",  # Amazon's SP-API (ADR-0137)
    }
)


class CassetteError(ValueError):
    """A cassette file is malformed."""


class CassetteMissError(AssertionError):
    """No interaction answers a request. Says what was asked (method, path, query keys), never header values."""


@dataclass(frozen=True)
class Interaction:
    method: str
    path: str
    query: Mapping[str, str]
    headers: Mapping[str, str]
    status: int
    response_headers: Mapping[str, str]
    body: bytes = field(repr=False)
    repeat: bool = False
    request_json: str | None = field(
        default=None, repr=False
    )  # the request body it answers, canonical; None: any


def canonical_json(value: Any) -> str:
    """A JSON value as one text, whatever the key order or spacing it was written with."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def request_body(raw: bytes | str | None) -> str | None:
    """A request's body as ``canonical_json``, or ``None`` when it has none or it is not JSON."""
    if not raw:
        return None
    try:
        return canonical_json(json.loads(raw))
    except ValueError:
        return None


@dataclass(frozen=True)
class Cassette:
    connector: str
    synthetic: bool
    reference: str | None
    interactions: tuple[Interaction, ...]


def _text_map(value: Any, at: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise CassetteError(f"{at}: an object of strings")
    return dict(value)


def _interaction(doc: Any, at: str) -> Interaction:
    if (
        not isinstance(doc, dict)
        or not isinstance(doc.get("request"), dict)
        or not isinstance(doc.get("response"), dict)
    ):
        raise CassetteError(f"{at}: request and response")
    req, resp = doc["request"], doc["response"]
    method, path = req.get("method"), req.get("path")
    if method not in METHODS or not isinstance(path, str) or not path.startswith("/"):
        raise CassetteError(f"{at}/request: a method and a path from /")
    status = resp.get("status")
    if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
        raise CassetteError(f"{at}/response/status: an HTTP status")
    if ("json" in resp) == ("body" in resp) and status != 204:
        raise CassetteError(f"{at}/response: json or body")
    if "json" in resp:
        body = json.dumps(resp["json"], ensure_ascii=False).encode()
    elif isinstance(resp.get("body"), str):
        body = resp["body"].encode()
    else:
        body = b""
    headers = _text_map(resp.get("headers"), f"{at}/response/headers")
    if "json" in resp and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json"
    repeat = doc.get("repeat", False)
    if not isinstance(repeat, bool):
        raise CassetteError(f"{at}/repeat: a boolean")
    return Interaction(
        method=method,
        path=path,
        query=_text_map(req.get("query"), f"{at}/request/query"),
        headers=_text_map(req.get("headers"), f"{at}/request/headers"),
        status=status,
        response_headers=headers,
        body=body,
        repeat=repeat,
        request_json=canonical_json(req["json"]) if "json" in req else None,
    )


def parse(doc: Any) -> Cassette:
    if not isinstance(doc, dict) or doc.get("cassette_version") != CASSETTE_VERSION:
        raise CassetteError("/cassette_version: 1")
    connector, synthetic, reference = doc.get("connector"), doc.get("synthetic"), doc.get("reference")
    if not isinstance(connector, str) or not isinstance(synthetic, bool):
        raise CassetteError("/: connector and synthetic")
    if synthetic and not (isinstance(reference, str) and reference.startswith("https://")):
        raise CassetteError("/reference: a synthetic cassette names the vendor reference it follows")
    items = doc.get("interactions")
    if not isinstance(items, list) or not items:
        raise CassetteError("/interactions: at least one")
    return Cassette(
        connector=connector,
        synthetic=synthetic,
        reference=reference if isinstance(reference, str) else None,
        interactions=tuple(_interaction(item, f"/interactions/{i}") for i, item in enumerate(items)),
    )


def load(path: Path) -> Cassette:
    return parse(json.loads(path.read_text(encoding="utf-8")))


def scrub_errors(cassette: Cassette) -> list[str]:
    """Request headers that sign in with anything but the fake credentials: a recording that kept a real one."""
    errors = []
    for i, item in enumerate(cassette.interactions):
        for name, value in item.headers.items():
            if name.lower() in AUTH_HEADERS and not any(marker in value for marker in FAKE_MARKERS):
                errors.append(f"/interactions/{i}/request/headers/{name}: not a fake credential")
    return errors


class ReplayAdapter(BaseAdapter):
    """A ``requests`` transport that answers from cassettes; mount it on a connector's session."""

    def __init__(self, *cassettes: Cassette) -> None:
        super().__init__()
        self.interactions = [i for c in cassettes for i in c.interactions]
        self._played: set[int] = set()
        self._lock = threading.Lock()
        self.calls: list[
            tuple[str, str, dict[str, str]]
        ] = []  # what was asked, in order (method, path, query)
        self.bodies: list[str | None] = []  # each call's JSON body (canonical), in the same order

    def match(
        self,
        method: str,
        path: str,
        query: Mapping[str, str],
        headers: Mapping[str, str],
        body: str | None = None,
    ) -> Interaction:
        lowered = {k.lower(): v for k, v in headers.items()}
        with self._lock:
            self.calls.append((method, path, dict(query)))
            self.bodies.append(body)
            for index, item in enumerate(self.interactions):
                if index in self._played or item.method != method or item.path != path or item.query != query:
                    continue
                if item.request_json is not None and item.request_json != body:
                    continue
                if any(lowered.get(k.lower()) != v for k, v in item.headers.items()):
                    continue
                if not item.repeat:
                    self._played.add(index)
                return item
        raise CassetteMissError(f"no interaction answers {method} {path} with query keys {sorted(query)}")

    def unplayed(self) -> list[int]:
        """Interactions that never answered: a test that expects a whole cassette to be read checks this is empty."""
        return [i for i, item in enumerate(self.interactions) if not item.repeat and i not in self._played]

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float | None, float | None] | None = None,
        verify: bool | str = True,
        cert: str | tuple[str, str] | None = None,
        proxies: dict[str, str] | None = None,
    ) -> requests.Response:
        parts = urlsplit(request.url or "")
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        headers = {k: v if isinstance(v, str) else v.decode("latin-1") for k, v in request.headers.items()}
        raw = request.body if isinstance(request.body, bytes | str) else None
        item = self.match(request.method or "GET", parts.path or "/", query, headers, request_body(raw))
        response = requests.Response()
        response.status_code = item.status
        response.headers = CaseInsensitiveDict(item.response_headers)
        response._content = item.body
        response._content_consumed = True  # a streamed read (a drive's download) takes it in chunks
        response.url = request.url or ""
        response.request = request
        response.reason = "cassette"
        response.encoding = "utf-8"
        return response

    def close(self) -> None:
        return None


class Recorder(BaseAdapter):
    """A ``requests`` transport that sends each request on ``inner`` (a real ``HTTPAdapter`` by default) and keeps the
    exchange as a cassette's interaction: a recording, which replaces a synthetic cassette (P4-Q1). Nothing real is
    kept. The cassette's request headers are ``headers`` (the fake credentials tests send), never the ones sent; every
    text in ``replace`` is written as its stand-in wherever it appears (a store's own address in a path, a link or a
    body; a key a vendor echoes); only the response headers named in ``keep_headers`` are kept. Check the result with
    ``scrub_errors`` and read it before committing it, as any recording."""

    def __init__(
        self,
        *,
        headers: Mapping[str, str],
        replace: Mapping[str, str] | None = None,
        keep_headers: tuple[str, ...] = ("Content-Type",),
        inner: BaseAdapter | None = None,
    ) -> None:
        super().__init__()
        self.inner = inner if inner is not None else requests.adapters.HTTPAdapter()
        self.headers = dict(headers)
        self.replace = dict(replace or {})
        self.keep_headers = tuple(h.lower() for h in keep_headers)
        self.interactions: list[dict[str, Any]] = []

    def _clean(self, text: str) -> str:
        for real, stand_in in self.replace.items():
            text = text.replace(real, stand_in)
        return text

    def send(  # the transport's own arguments, passed through whole
        self, request: requests.PreparedRequest, *args: Any, **kwargs: Any
    ) -> requests.Response:
        response = self.inner.send(request, *args, **kwargs)
        parts = urlsplit(request.url or "")
        recorded: dict[str, Any] = {
            "method": request.method or "GET",
            "path": self._clean(parts.path or "/"),
            "query": {k: self._clean(v) for k, v in parse_qsl(parts.query, keep_blank_values=True)},
            "headers": dict(self.headers),
        }
        raw = request.body if isinstance(request.body, bytes | str) else None
        if (body := request_body(raw)) is not None:
            recorded["json"] = json.loads(self._clean(body))
        answer: dict[str, Any] = {
            "status": response.status_code,
            "headers": {
                k: self._clean(v) for k, v in response.headers.items() if k.lower() in self.keep_headers
            },
        }
        text = self._clean(response.content.decode("utf-8", errors="replace"))
        try:
            answer["json"] = json.loads(text)
        except ValueError:
            if response.status_code != 204:
                answer["body"] = text
        self.interactions.append({"request": recorded, "response": answer})
        return response

    def cassette(self, connector: str, reference: str | None = None) -> dict[str, Any]:
        """The recording as a cassette file holds it (``synthetic: false``)."""
        doc: dict[str, Any] = {
            "cassette_version": CASSETTE_VERSION,
            "connector": connector,
            "synthetic": False,
            "interactions": list(self.interactions),
        }
        if reference is not None:
            doc["reference"] = reference
        parse(doc)  # a recording is a cassette like any other
        return doc

    def close(self) -> None:
        self.inner.close()
