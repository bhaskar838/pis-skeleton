"""``RestConnector``: a connector over a REST API, on dlt's REST client and paginators (plan D2, ADR-0116).

The P4-T4a spike found that dlt's declarative source runs without a pipeline and takes a cursor start from us, but
its incremental machinery then keeps no state at all. So the SDK uses the parts that need none: ``RESTClient`` (whose
pages carry the raw response, for landing), dlt's paginators built from their declarative config
(``create_paginator``), and dlt's session, retried by ``ratelimit.Retrier`` (429 and 5xx, ``Retry-After``, backoff
with jitter, a token per attempt when a limiter is set; ADR-0126). The cursor is
DCS's (``state.CursorTracker``): the start goes into the request as the stream's parameters say, and records the
vendor returns again are dropped.

A connector is a subclass: its ``spec.json`` beside its module, a ``RestStream`` per stream (path, records, paginator,
parameters with ``{start}`` and ``{end}``, or a search's JSON body built from them), how it signs in and where a check
asks. Errors leave ``read`` as a
``ConnectorError`` with a reason code; the vendor's words never do (they can echo what was sent).

Where requests go is ``base_for``: the vendor simulator's address when the deployment sets one, else ``BASE_URL``. A
vendor that answers each account at its own address names it in the sign-in's token answer: the provider keeps that
field (``keep``, checked against its pattern) and the connector reads it as ``BASE_FROM``; a connector whose address
is a setting overrides ``base_for`` and checks the setting there (ADR-0130). The acquire worker's egress guard
allows the address ``base_for`` gives and no other.
"""

from __future__ import annotations

import importlib.resources
import json
import logging
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Literal

import requests

# dlt, as the SDK runs it: no anonymous telemetry, ever, and its own logger at WARNING, whatever the environment says
# (at DEBUG it logs request headers; its warnings name settings and paths, never values).
os.environ["RUNTIME__DLTHUB_TELEMETRY"] = "false"
os.environ["RUNTIME__LOG_LEVEL"] = "WARNING"

from dlt.common import jsonpath
from dlt.sources.helpers.requests import Client
from dlt.sources.helpers.rest_client.client import RESTClient
from dlt.sources.helpers.rest_client.exceptions import IgnoreResponseException
from dlt.sources.rest_api.config_setup import create_paginator

from dcs_connector_sdk.ratelimit import Retrier
from dcs_connector_sdk.state import CursorKind, CursorTracker, StreamState, order
from dcs_connector_sdk.types import (
    CheckReason,
    CheckResult,
    Event,
    LogEvent,
    Page,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)
from dcs_connector_sdk.webhooks import check_spec
from dcs_contracts.connector_spec import ConnectorSpec, Stream, validate_spec

ParamFormat = Literal["unix", "unix_ms", "iso", "date", "raw"]
REQUEST_TIMEOUT_S = 60


class ConnectorError(Exception):
    """A read or check that cannot go on. ``reason`` is a ``CheckReason``; ``status`` the HTTP status if any."""

    def __init__(self, reason: CheckReason, *, stream: str | None = None, status: int | None = None) -> None:
        super().__init__(f"{reason}{f' ({status})' if status else ''}{f' in {stream}' if stream else ''}")
        self.reason, self.stream, self.status = reason, stream, status


BodyBuilder = Callable[[str | None, str], Mapping[str, Any]]


@dataclass(frozen=True)
class RestStream:
    """How one stream is read. ``params`` may hold ``{start}`` (the cursor to read from, inclusive) and ``{end}`` (the
    moment the sync started), formatted as ``param_format`` says; a stream without a cursor is read whole.

    A search API (ADR-0124 §1) is read with ``method="POST"`` and ``body``: the JSON body from the formatted start
    (``None``: from the beginning) and end; its paginator puts the next page's cursor in the body (dlt's
    ``cursor_body_path``). ``max_pages``: a vendor that refuses to page further (HubSpot's search, 10,000 results)
    is read that far and the read ends there (``page_cap_reached``); only safe when the records come in cursor
    order, so the next sync goes on from where this one stopped.

    ``query`` and ``request_headers`` build query parameters and headers from the same formatted start and end, for a
    vendor whose filter is not a parameter of its own: a query language (Salesforce's SOQL in ``q``) or a header
    (Zoho's ``If-Modified-Since``). Both are sent with every page (ADR-0130).

    ``transform`` turns each record as the vendor sends it into the record DCS keeps, before the cursor reads it: a
    vendor that sends a record as a list of name and value pairs (LeadSquared's leads) gives an object. It raises
    ``ValueError`` for a record it cannot read. The page as received still goes to landing (ADR-0131).

    ``absent_is_empty``: an answer whose object for the records lacks their key is an empty page, for a vendor that
    leaves the key out when it has none (QuickBooks' ``QueryResponse`` without ``Invoice``, ADR-0133); a missing
    object, or a missing key without the flag, is a changed API and fails.

    ``lookback``: for figures the vendor restates (an ad's conversions, counted days later), each read of a date-time
    cursor starts this long before the stream's state and admits every record from there again; the loader keeps one
    row per record, updated in place. A read with nothing newer keeps the state (ADR-0138)."""

    path: str
    data_selector: (
        str | None
    )  # a JSONPath to the records; None: the body is the records (a list, or one object)
    paginator: (
        Any  # a dlt paginator config ("single_page", {"type": "offset", ...}), or a class making a fresh one
    )
    params: Mapping[str, str] = field(default_factory=dict)
    cursor_kind: CursorKind | None = None
    param_format: ParamFormat = "raw"
    method: Literal["GET", "POST"] = "GET"
    body: BodyBuilder | None = None
    max_pages: int | None = None
    query: BodyBuilder | None = None
    request_headers: BodyBuilder | None = None
    transform: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    absent_is_empty: bool = False
    lookback: timedelta | None = None


def format_param(value: Any, kind: CursorKind, how: ParamFormat) -> str:
    """A cursor value (as received, or a start date) as the vendor's parameter wants it."""
    if how == "raw":
        return str(value)
    moment = (
        value if isinstance(value, datetime) else order("datetime", value) if kind == "datetime" else None
    )
    if moment is None:
        raise ValueError("a date-time format for a cursor that is not a date-time")
    if how == "unix":
        return str(int(moment.timestamp()))
    if how == "unix_ms":
        return str(int(moment.timestamp() * 1000))
    if how == "date":
        return moment.date().isoformat()
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _reason_for(status: int) -> CheckReason:
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    return "vendor_error"


def default_session(
    *, max_attempts: int = 5, backoff: float = 1.0, max_delay_s: float = 300
) -> requests.Session:
    """dlt's session (its timeout and connection pool), its ``send`` retried by the SDK's ``Retrier``: 429 and 5xx
    retried with backoff and jitter, ``Retry-After`` honoured; ``ratelimit.limit`` adds a token per attempt."""
    session: requests.Session = Client(
        request_timeout=REQUEST_TIMEOUT_S,
        request_max_attempts=1,  # dlt's retry tries once; the Retrier does the rest
        raise_for_status=False,
    ).session  # the first session starts dlt's logger
    quiet_dlt()
    session.send = Retrier(  # type: ignore[method-assign]
        session.send, attempts=max_attempts, backoff=backoff, max_delay_s=max_delay_s
    )
    return session


def quiet_dlt() -> None:
    """dlt's logger at WARNING or above: at DEBUG it logs request headers, at INFO request URLs."""
    dlt_logger = logging.getLogger("dlt")
    dlt_logger.setLevel(max(logging.WARNING, dlt_logger.level))


class RestConnector:
    """Subclass, set ``id``, ``version``, ``BASE_URL`` and ``STREAMS``, put ``spec.json`` beside the module, and say
    how the connector signs in (``auth``) and where a check asks (``CHECK``)."""

    id: ClassVar[str]
    version: ClassVar[str]
    BASE_URL: ClassVar[str]
    STREAMS: ClassVar[Mapping[str, RestStream]]
    CHECK: ClassVar[tuple[str, Mapping[str, str]]]  # a cheap read that needs the credentials: (path, params)
    HOSTS: ClassVar[
        tuple[str, ...]
    ] = ()  # other hosts it reaches (a report's download), for the egress guard
    START_SETTING: ClassVar[str | None] = "start_date"
    BASE_FROM: ClassVar[str | None] = None  # the kept token-answer field that is the account's API address
    SPEC_DOC: ClassVar[Mapping[str, Any] | None] = None  # the spec inline instead of spec.json (tests)

    def __init__(
        self, session: requests.Session | None = None, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.session = session if session is not None else default_session()
        quiet_dlt()
        self.clock = clock or (lambda: datetime.now(UTC))
        self._spec: ConnectorSpec | None = None

    # -- what a subclass says ---------------------------------------------------------------------------------------
    def auth(self, cfg: ResolvedConfig) -> requests.auth.AuthBase | None:
        raise NotImplementedError

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {}

    def stream_for(self, cfg: ResolvedConfig, name: str) -> RestStream:
        """How one stream is read this time: its ``RestStream``, unless the vendor must be asked first (Freshsales:
        the ID of the list view a stream reads, ADR-0131). Its errors end the stream like a page's."""
        return self.STREAMS[name]

    def streams_named(self) -> Iterable[str]:
        """The streams its spec must name: ``STREAMS``' (a drive's one stream of files, which no page holds)."""
        return self.STREAMS

    def answer_status(self, response: requests.Response) -> int:
        """The status an answer means: its own, unless the vendor says otherwise in a 200's body. A GraphQL API
        answers a throttled query or a field it does not grant with 200 and an error (Shopify's, ADR-0136); a
        subclass reads it as the 429 or 403 it means, and a 429 sets ``Retry-After``, so the session's ``Retrier``
        waits and tries again as for any 429."""
        return response.status_code

    def _respond(self, response: requests.Response, *args: Any, **kwargs: Any) -> None:
        """A page's response hook: the status the answer means, then ``_raise``."""
        status = self.answer_status(response)
        if status != response.status_code:
            response.status_code = status
        _raise(response)

    def reason_for(self, response: requests.Response) -> CheckReason:
        """The reason code for an error answer, by its status. A vendor that answers a bad key with another status
        (Razorpay: 400) reads its own error code here; only the code leaves, never the vendor's words."""
        return _reason_for(response.status_code)

    # -- the Protocol -----------------------------------------------------------------------------------------------
    def spec(self) -> ConnectorSpec:
        if self._spec is None:
            if self.SPEC_DOC is not None:
                doc: Any = json.loads(json.dumps(self.SPEC_DOC))
            else:
                package = type(self).__module__.rsplit(".", 1)[0]
                doc = json.loads(
                    importlib.resources.files(package).joinpath("spec.json").read_text(encoding="utf-8")
                )
            spec = validate_spec(doc)
            if spec["connector"] != self.id or spec["version"] != self.version:
                raise ValueError("spec.json names another connector or version")
            missing = {s["name"] for s in spec["streams"]} ^ set(self.streams_named())
            if missing:
                raise ValueError("spec.json and STREAMS name different streams")
            check_spec(spec)
            self._spec = spec
        return self._spec

    def webhook_records(self, event: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
        """A verified webhook event (its body, parsed) as ``(stream, record)`` pairs, for the streams the spec's
        ``webhooks`` name; an event of no interest yields nothing. Raise ``ValueError`` for one that is not what the
        vendor documents. Only connectors whose spec has ``webhooks`` need it (ADR-0127)."""
        raise NotImplementedError

    def webhook_time(self, event: Any) -> datetime:
        """When the vendor says a verified event happened (aware), read from the signed event itself: what its
        records were true as of. A batch's events are ordered by it, and a batch is no newer than its oldest event,
        so a late or replayed one never overwrites a newer read (ADR-0127). Raise ``ValueError`` when the event has
        none. Only connectors whose spec has ``webhooks`` need it."""
        raise NotImplementedError

    def discover(self, cfg: ResolvedConfig) -> list[StreamDescriptor]:
        return [
            StreamDescriptor(
                name=s["name"],
                title=s["title"],
                primary_key=tuple(s["primary_key"]),
                cursor_field=s["cursor_field"],
                supports_incremental=s["cursor_field"] is not None,
            )
            for s in self.spec()["streams"]
        ]

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        """What the settings and credentials break in the spec (paths and rules, never values)."""
        from jsonschema import Draft202012Validator

        spec = self.spec()
        checker = Draft202012Validator(
            dict(spec["config_schema"]), format_checker=Draft202012Validator.FORMAT_CHECKER
        )
        errors = sorted(
            {
                f"/settings/{'/'.join(map(str, e.absolute_path))}: {e.validator}"
                for e in checker.iter_errors(dict(cfg.settings))
            }
        )
        auth = next((a for a in spec["auth"] if a["type"] == cfg.auth_type), None)
        if auth is None:
            return [*errors, "/auth_type: not offered by the connector"]
        if auth["type"] == "oauth2":
            if not cfg.credentials.get("access_token"):
                errors.append("/credentials/access_token: required")
        elif auth["type"] == "generated_key_pair":  # a database's (ADR-0152); no REST API signs in so
            errors.append("/auth_type: not offered by the connector")
        else:
            errors += [
                f"/credentials/{f['name']}: required"
                for f in auth["fields"]
                if not cfg.credentials.get(f["name"])
            ]
        if not errors:
            try:
                self.base_for(spec, cfg)
            except ConnectorError:
                errors.append(
                    f"/credentials/{self.BASE_FROM}: the sign-in's address"
                    if self.BASE_FROM and cfg.auth_type == "oauth2"
                    else "/settings: the address"
                )
        return errors

    @classmethod
    def base_for(cls, spec: ConnectorSpec, cfg: ResolvedConfig) -> str:
        """Where this source's requests go: the simulator's address when set; else, for a connector whose API
        address is the account's (``BASE_FROM``), the address its sign-in answered, which must still fit the
        provider's pattern; else ``BASE_URL``. A subclass whose address is a setting overrides this and raises
        ``ConnectorError("invalid_settings")`` for one it does not reach."""
        if cfg.base_url:
            return cfg.base_url
        if cls.BASE_FROM is not None and cfg.auth_type == "oauth2":
            return kept_base(spec, cfg, cls.BASE_FROM)
        return cls.BASE_URL

    def check_request(self, cfg: ResolvedConfig) -> tuple[str, Mapping[str, str]]:
        """Where a check asks: ``CHECK``, unless the path is the account's (QuickBooks' company, ADR-0133)."""
        return self.CHECK

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        path, params = self.check_request(cfg)
        try:
            response = self.session.get(
                self._url(cfg, path),
                params=dict(params),
                auth=self.auth(cfg),
                headers=self.headers(cfg),
                timeout=REQUEST_TIMEOUT_S,
            )
        except (requests.ConnectionError, requests.Timeout):
            return CheckResult(False, "unreachable")
        except ConnectorError as exc:  # the egress guard refuses an address before any request
            return CheckResult(False, exc.reason)
        if (status := self.answer_status(response)) >= 400:
            response.status_code = status
            return CheckResult(False, self.reason_for(response))
        try:
            response.json()
        except ValueError:
            return CheckResult(False, "vendor_error")
        return CheckResult(True)

    def read(
        self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Mapping[str, StreamState]
    ) -> Iterator[Event]:
        if self.settings_errors(cfg):
            raise ConnectorError("invalid_settings")
        by_name = {s["name"]: s for s in self.spec()["streams"]}
        started = self.clock()
        for selection in streams:
            if selection.name not in by_name:
                raise ConnectorError("invalid_settings", stream=selection.name)
            yield from self._read_stream(cfg, by_name[selection.name], selection, state, started)

    # -- reading ----------------------------------------------------------------------------------------------------
    def call(self, cfg: ResolvedConfig, method: str, path: str, **kw: Any) -> requests.Response:
        """One request beside a stream's pages (a lookup, a Bulk API job): to ``base_for``'s address, signed in, on the
        connector's session; an error status raises ``ConnectorError`` by its reason, never the vendor's words."""
        headers = {**self.headers(cfg), **kw.pop("headers", {})}
        response = self.session.request(
            method,
            self._url(cfg, path),
            auth=self.auth(cfg),
            headers=headers,
            timeout=REQUEST_TIMEOUT_S,
            **kw,
        )
        if (status := self.answer_status(response)) >= 400:
            response.status_code = status
            raise ConnectorError(self.reason_for(response), status=status)
        return response

    def _url(self, cfg: ResolvedConfig, path: str) -> str:
        return self.base_for(self.spec(), cfg).rstrip("/") + "/" + path.lstrip("/")

    def start_value(self, cfg: ResolvedConfig) -> datetime | None:
        """Where a stream never read before starts: the start date setting, at midnight UTC."""
        raw = cfg.settings.get(self.START_SETTING) if self.START_SETTING else None
        if not raw:
            return None
        day = date.fromisoformat(str(raw))
        return datetime(day.year, day.month, day.day, tzinfo=UTC)

    def _bounds(
        self, cfg: ResolvedConfig, rest: RestStream, start: StreamState, started: datetime
    ) -> tuple[str | None, str]:
        """The stream's start (``None``: from the beginning) and end, formatted as its parameters want them."""
        end = format_param(started, "datetime", rest.param_format if rest.param_format != "raw" else "iso")
        if rest.cursor_kind is None:
            return None, end
        begin: Any = start.cursor if start.cursor is not None else self.start_value(cfg)
        return (None if begin is None else format_param(begin, rest.cursor_kind, rest.param_format)), end

    def _params(
        self, cfg: ResolvedConfig, rest: RestStream, start: StreamState, started: datetime
    ) -> dict[str, str]:
        begin, end = self._bounds(cfg, rest, start, started)
        if rest.cursor_kind is None:
            params = dict(rest.params)
        else:
            params = {}
            for key, template in rest.params.items():
                if "{start}" in template and begin is None:
                    continue  # nothing to start from: read from the beginning
                params[key] = template.replace("{start}", begin or "").replace("{end}", end)
        if rest.query is not None:
            params.update(rest.query(begin, end))
        return params

    def _headers(
        self, cfg: ResolvedConfig, rest: RestStream, start: StreamState, started: datetime
    ) -> dict[str, str] | None:
        if rest.request_headers is None:
            return None
        return dict(rest.request_headers(*self._bounds(cfg, rest, start, started)))

    def _body(
        self, cfg: ResolvedConfig, rest: RestStream, start: StreamState, started: datetime
    ) -> dict[str, Any] | None:
        if rest.body is None:
            return None
        return dict(rest.body(*self._bounds(cfg, rest, start, started)))

    def _read_stream(
        self,
        cfg: ResolvedConfig,
        stream: Stream,
        selection: StreamSelection,
        state: Mapping[str, StreamState],
        started: datetime,
    ) -> Iterator[Event]:
        name = stream["name"]
        with _errors(self, name):
            rest = self.stream_for(cfg, name)
        start = StreamState() if selection.full_refresh else state.get(name, StreamState())
        keep = None
        if rest.lookback is not None and rest.cursor_kind == "datetime" and start.cursor is not None:
            keep = start  # restated figures: read again from the lookback before the state (ADR-0138)
            start = StreamState((order("datetime", start.cursor) - rest.lookback).isoformat())
        tracker = (
            CursorTracker(rest.cursor_kind, stream["cursor_field"], stream["primary_key"], start, keep)
            if rest.cursor_kind is not None and stream["cursor_field"] is not None
            else None
        )
        client = _Client(
            base_url=self.base_for(self.spec(), cfg),
            headers=self.headers(cfg),
            auth=self.auth(cfg),
            paginator=(  # a new one per read: dlt's paginators keep their place
                rest.paginator() if callable(rest.paginator) else create_paginator(rest.paginator)
            ),
            data_selector=rest.data_selector or "$",
            session=self.session,
        )
        client.absent_is_empty = rest.absent_is_empty
        pages = client.paginate(
            rest.path,
            method=rest.method,
            params=self._params(cfg, rest, start, started),
            json=self._body(cfg, rest, start, started),
            headers=self._headers(cfg, rest, start, started),
            hooks={"response": [self._respond]},
        )
        sequence = 0
        with _errors(self, name):
            for page in pages:
                sequence += 1
                response = page.response
                records = [
                    rest.transform(r) if rest.transform is not None and isinstance(r, Mapping) else r
                    for r in page
                ]
                kept = [
                    (i, r)
                    for i, r in enumerate(records)
                    if isinstance(r, Mapping) and (tracker is None or tracker.admit(r))
                ]
                if strays := sum(1 for r in records if not isinstance(r, Mapping)):
                    yield LogEvent("warning", "record_not_an_object", name, strays)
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
                capped = rest.max_pages is not None and sequence >= rest.max_pages
                if (
                    capped and page.paginator is not None and page.paginator.has_next_page
                ):  # dlt's copy, as read
                    yield LogEvent("info", "page_cap_reached", name)  # the next sync goes on from the cursor
                    break  # before dlt asks for the page the vendor would refuse
        yield from closing_events(name, tracker)


@contextmanager
def _errors(connector: RestConnector, name: str) -> Iterator[None]:
    """A stream's failures as ``ConnectorError`` by reason, naming the stream: a vendor's error status (after dlt's
    retries), no answer, or an answer that is not what the API documents."""
    try:
        yield
    except ConnectorError as exc:
        raise ConnectorError(exc.reason, stream=name, status=exc.status) from None
    except requests.HTTPError as exc:  # after dlt's retries
        if exc.response is None:
            raise ConnectorError("vendor_error", stream=name) from None
        status = exc.response.status_code
        raise ConnectorError(connector.reason_for(exc.response), stream=name, status=status) from None
    except (requests.ConnectionError, requests.Timeout):
        raise ConnectorError("unreachable", stream=name) from None
    except ValueError:  # a body that is not JSON, or records not where the API documents them
        raise ConnectorError("vendor_error", stream=name) from None


def closing_events(name: str, tracker: CursorTracker | None) -> Iterator[Event]:
    """How a stream's read ends: what its cursor dropped or could not read, then its checkpoint (for a connector that
    reads a stream its own way, as Salesforce's Bulk API streams are)."""
    if tracker is not None:
        for code, count in (
            ("cursor_unreadable", tracker.unreadable),
            ("records_before_cursor", tracker.before_cursor),
            ("records_read_again", tracker.repeated),
        ):
            if count:
                yield LogEvent("info" if code == "records_read_again" else "warning", code, name, count)
        if tracker.boundary_full:
            yield LogEvent("warning", "boundary_full", name)
    yield StateCheckpoint(name, tracker.state() if tracker is not None else StreamState())


def kept_base(spec: ConnectorSpec, cfg: ResolvedConfig, name: str) -> str:
    """The account's API address its sign-in answered (the credential's ``name`` field), if it still fits the
    pattern the connector's OAuth provider keeps it by; else ``ConnectorError("invalid_settings")``."""
    from dcs_connector_sdk.oauth import load_providers  # the providers' files are read once, at first use

    auth = next((a for a in spec["auth"] if a["type"] == "oauth2"), None)
    provider = load_providers().get(str(auth.get("provider"))) if auth is not None else None
    rule = provider.keep.get(name) if provider is not None else None
    value = cfg.credentials.get(name)
    if rule is None or not rule.fits(value):
        raise ConnectorError("invalid_settings")
    return str(value).rstrip("/")


def _raise(response: requests.Response, *args: Any, **kwargs: Any) -> None:
    """An error status as an ``HTTPError`` holding the response, which dlt's retry reads (429 and 5xx are tried
    again); the message is the status alone, never the vendor's words. ``204 No Content`` and ``304 Not Modified``
    end the stream: the vendor has no records to send (Zoho, which does not say which it answers when nothing changed
    since ``If-Modified-Since``)."""
    if response.status_code in (204, 304):
        raise IgnoreResponseException
    if response.status_code >= 400:
        raise requests.HTTPError(f"HTTP {response.status_code}", response=response)


def _parent_found(selector: Any, body: Any) -> bool:
    """Whether the object that would hold the records is there (``QueryResponse`` for ``QueryResponse.Invoice``)."""
    text = str(selector)
    if "." not in text:
        return isinstance(body, Mapping)
    found = jsonpath.find_values(text.rsplit(".", 1)[0], body)
    return len(found) == 1 and isinstance(found[0], Mapping)


class _Client(RESTClient):
    """dlt's client, with two changes to how a page's records are found:

    * numbers keep the text the vendor wrote (``1200.50``, ``1E+5``), as Bronze keeps a file's (ADR-0022): the page
      is parsed with ``Decimal`` for fractions, never ``float``;
    * records missing from where the API documents them are an error, not an empty page: a changed API must not
      look like a quiet day (unless the stream says the vendor leaves the key out when it has none). ``null`` there is
      an empty page."""

    absent_is_empty: bool = False

    def extract_response(self, response: requests.Response, data_selector: Any) -> list[Any]:
        body = json.loads(response.content or b"null", parse_float=Decimal)
        found = jsonpath.find_values(data_selector, body)
        if not found:
            if self.absent_is_empty and _parent_found(data_selector, body):
                return []
            raise ValueError("no records where the API documents them")
        data = found[0] if len(found) == 1 else found
        if data is None:
            return []
        return data if isinstance(data, list) else [data]
