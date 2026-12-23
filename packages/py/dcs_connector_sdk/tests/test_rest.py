"""``RestConnector`` on dlt's REST client: pages, cursors from DCS's state, retries and errors by reason (ADR-0116)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests
from requests.adapters import BaseAdapter

from dcs_connector_sdk.cassette import load
from dcs_connector_sdk.ratelimit import Retrier
from dcs_connector_sdk.rest import ConnectorError, RestConnector, default_session, format_param
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import (
    CheckResult,
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamSelection,
)

FIRST = {"updated_since": "1767225600", "until": "1796083200"}  # 2026-01-01 → the sync's start, 2026-12-01
ORDERS = StreamSelection("orders")


def _orders(*pages: tuple[str, list[dict[str, Any]], int], since: str = "1767225600", **kw: Any) -> list[Any]:
    return [
        interaction(
            "/v1/orders",
            {"updated_since": since, "until": "1796083200", "offset": offset, "limit": "2"},
            json={"data": data, "total": total},
            **kw,
        )
        for offset, data, total in pages
    ]


class Refuse(BaseAdapter):
    """A transport that fails before any answer, as a DNS failure, a timeout or the egress guard does."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error, self.sent = error, 0

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.sent += 1
        raise self.error

    def close(self) -> None:
        return None


# -- the spec ---------------------------------------------------------------------------------------------------------


def test_the_spec_is_the_connectors_and_streams_come_from_it(make_acme: Any, cfg: ResolvedConfig) -> None:
    acme, _ = make_acme()
    assert acme.spec()["connector"] == "acme" and acme.spec() is acme.spec()
    orders, plans = acme.discover(cfg)
    assert (orders.name, orders.primary_key, orders.cursor_field, orders.supports_incremental) == (
        "orders",
        ("id",),
        "updated_at",
        True,
    )
    assert (plans.name, plans.cursor_field, plans.supports_incremental) == ("plans", None, False)


def test_a_spec_that_names_another_connector_or_other_streams_is_refused(acme_cls: Any) -> None:
    other_version = type("Other", (acme_cls,), {"version": "2.0.0"})
    with pytest.raises(ValueError, match="another connector or version"):
        other_version(requests.Session()).spec()
    fewer = type("Fewer", (acme_cls,), {"STREAMS": {"orders": acme_cls.STREAMS["orders"]}})
    with pytest.raises(ValueError, match="different streams"):
        fewer(requests.Session()).spec()


def test_a_connector_without_an_inline_spec_reads_spec_json_beside_its_module(acme_cls: Any) -> None:
    # The SDK's own package has no spec.json: a connector module there finds none.
    beside = type("Beside", (acme_cls,), {"SPEC_DOC": None, "__module__": "dcs_connector_sdk.rest"})
    with pytest.raises(FileNotFoundError):
        beside(requests.Session()).spec()


def test_a_subclass_must_say_how_it_signs_in(cfg: ResolvedConfig) -> None:
    with pytest.raises(NotImplementedError):
        RestConnector(requests.Session()).auth(cfg)
    assert RestConnector(requests.Session()).headers(cfg) == {}


def test_the_default_session_is_dlts_retried_by_the_sdk() -> None:
    session = default_session(max_attempts=3, backoff=2, max_delay_s=60)
    assert isinstance(session, requests.Session)
    send = vars(session)["send"]
    assert isinstance(send, Retrier) and (send.attempts, send.backoff, send.max_delay_s) == (3, 2, 60)
    assert send.limiter is None  # until the worker sets one (ratelimit.limit)
    assert hasattr(send.send, "__wrapped__")  # dlt's own retry, under it, tries once


# -- settings ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("settings", "auth_type", "credentials", "errors"),
    [
        ({"start_date": "2026-01-01"}, "api_key", {"api_key": "k"}, []),
        ({}, "api_key", {"api_key": "k"}, []),
        ({"start_date": "first of may"}, "api_key", {"api_key": "k"}, ["/settings/start_date: format"]),
        (
            {"region": "us", "extra": 1},
            "api_key",
            {"api_key": "k"},
            ["/settings/: additionalProperties", "/settings/region: enum"],
        ),
        ({}, "api_key", {}, ["/credentials/api_key: required"]),
        ({}, "api_key", {"api_key": ""}, ["/credentials/api_key: required"]),
        ({}, "oauth2", {"access_token": "t"}, []),
        ({}, "oauth2", {}, ["/credentials/access_token: required"]),
        ({}, "basic", {"username": "u"}, ["/auth_type: not offered by the connector"]),
    ],
)
def test_settings_errors_name_paths_and_rules_never_values(
    make_acme: Any, settings: dict[str, Any], auth_type: str, credentials: dict[str, str], errors: list[str]
) -> None:
    acme, _ = make_acme()
    assert acme.settings_errors(ResolvedConfig(settings, auth_type, credentials)) == errors


def test_credentials_never_show_in_a_config_repr(cfg: ResolvedConfig) -> None:
    assert "cassette-key" not in repr(cfg)


# -- check ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "result"),
    [
        (200, None, CheckResult(True)),
        (401, None, CheckResult(False, "unauthorized")),
        (403, None, CheckResult(False, "forbidden")),
        (404, None, CheckResult(False, "not_found")),
        (429, None, CheckResult(False, "rate_limited")),
        (500, None, CheckResult(False, "vendor_error")),
        (200, "<html>maintenance</html>", CheckResult(False, "vendor_error")),
    ],
)
def test_a_check_says_why_it_failed_by_reason(
    make_acme: Any, cfg: ResolvedConfig, status: int, body: str | None, result: CheckResult
) -> None:
    acme, replay = make_acme(
        cassette("acme", interaction("/v1/me", status=status, body=body, json={"id": "acct_1"}, repeat=True)),
    )
    assert acme.check(cfg) == result
    assert replay.calls[0] == ("GET", "/v1/me", {})


def test_a_check_with_bad_settings_asks_nothing(make_acme: Any, cfg: ResolvedConfig) -> None:
    acme, replay = make_acme()
    assert acme.check(dataclasses.replace(cfg, credentials={})) == CheckResult(False, "invalid_settings")
    assert replay.calls == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (requests.ConnectionError("no route"), "unreachable"),
        (requests.Timeout("slow"), "unreachable"),
        (ConnectorError("blocked_address"), "blocked_address"),
    ],
)
def test_a_check_that_gets_no_answer_says_so(
    make_acme: Any, cfg: ResolvedConfig, error: Exception, reason: str
) -> None:
    acme, _ = make_acme(adapter=Refuse(error))
    assert acme.check(cfg) == CheckResult(False, reason)  # type: ignore[arg-type]


def test_a_check_goes_to_the_deployments_address_when_it_has_one(make_acme: Any, cfg: ResolvedConfig) -> None:
    seen: list[str] = []

    class Record(Refuse):
        def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            seen.append(request.url or "")
            return super().send(request, **kwargs)

    acme, _ = make_acme(adapter=Record(requests.ConnectionError()))
    acme.session.mount("http://", Record(requests.ConnectionError()))
    acme.check(dataclasses.replace(cfg, base_url="http://simulator:8080/acme/"))
    assert seen[0] == "http://simulator:8080/acme/v1/me"


# -- read: first sync, next sync --------------------------------------------------------------------------------------


def test_a_first_sync_reads_every_page_from_the_start_date(
    make_acme: Any, cfg: ResolvedConfig, cassettes: Path
) -> None:
    acme, replay = make_acme(load(cassettes / "acme_orders.json"))
    out = collect(acme.read(cfg, [ORDERS], {}))
    assert replay.unplayed() == []
    assert [r["id"] for r in out.records["orders"]] == ["ord_1", "ord_2", "ord_3", "ord_4", "ord_5"]
    assert out.order == ["batch:orders", "batch:orders", "batch:orders", "state:orders"]
    pages = out.pages["orders"]
    assert [p.sequence for p in pages] == [1, 2, 3]
    assert pages[0].status == 200 and pages[0].content_type == "application/json; charset=utf-8"
    assert b'"ord_1"' in pages[0].body  # the answer as received, for the landing zone
    assert out.records["orders"][0]["customer"] == {"city": "Pune"}  # records as the vendor sent them
    state = out.states["orders"]
    assert state.cursor == "2026-03-02T09:00:00Z"
    assert state.boundary == {record_key({"id": "ord_2"}, ["id"]), record_key({"id": "ord_3"}, ["id"])}
    assert out.logs == []


def test_the_next_sync_starts_at_the_cursor_and_drops_what_it_read_before(
    make_acme: Any, cfg: ResolvedConfig
) -> None:
    start = StreamState("2026-03-02T09:00:00Z", frozenset({record_key({"id": "ord_2"}, ["id"])}))
    acme, replay = make_acme(
        cassette(
            "acme",
            *_orders(
                (
                    "0",
                    [
                        {"id": "ord_2", "updated_at": "2026-03-02T09:00:00Z"},
                        {"id": "ord_3", "updated_at": "2026-03-05T10:00:00Z"},
                    ],
                    4,
                ),
                (
                    "2",
                    [
                        {"id": "ord_6", "updated_at": "2026-03-02T09:00:00Z"},
                        {"id": "ord_0", "updated_at": "2026-02-01T00:00:00Z"},
                    ],
                    4,
                ),
                since="1772442000",
            ),
        )
    )
    out = collect(acme.read(cfg, [ORDERS], {"orders": start}))
    assert replay.unplayed() == []
    assert [r["id"] for r in out.records["orders"]] == ["ord_3", "ord_6"]
    assert out.logs == [
        LogEvent("warning", "records_before_cursor", "orders", 1),
        LogEvent("info", "records_read_again", "orders", 1),
    ]
    assert out.states["orders"] == StreamState(
        "2026-03-05T10:00:00Z", frozenset({record_key({"id": "ord_3"}, ["id"])})
    )


def test_a_full_refresh_reads_from_the_start_date_again(make_acme: Any, cfg: ResolvedConfig) -> None:
    acme, replay = make_acme(
        cassette("acme", *_orders(("0", [{"id": "ord_1", "updated_at": "2026-02-01T08:00:00Z"}], 1)))
    )
    old = StreamState("2026-03-02T09:00:00Z", frozenset())
    out = collect(acme.read(cfg, [StreamSelection("orders", full_refresh=True)], {"orders": old}))
    assert replay.unplayed() == []
    assert out.states["orders"].cursor == "2026-02-01T08:00:00Z"


def test_a_stream_without_a_start_reads_from_the_beginning(make_acme: Any, cfg: ResolvedConfig) -> None:
    acme, replay = make_acme(
        cassette(
            "acme",
            interaction(
                "/v1/orders",
                {"until": "1796083200", "offset": "0", "limit": "2"},
                json={"data": [], "total": 0},
            ),
        )
    )
    out = collect(acme.read(dataclasses.replace(cfg, settings={}), [ORDERS], {}))
    assert replay.unplayed() == [] and out.records["orders"] == []
    assert out.states["orders"] == StreamState()  # nothing read: nothing to start from next time


def test_a_stream_without_a_cursor_is_read_whole_every_time(make_acme: Any, cfg: ResolvedConfig) -> None:
    acme, replay = make_acme(
        cassette("acme", interaction("/v1/plans", json={"data": [{"id": "pl_1"}, "stray", {"id": "pl_2"}]}))
    )
    out = collect(acme.read(cfg, [StreamSelection("plans")], {"plans": StreamState(5)}))
    assert replay.calls == [("GET", "/v1/plans", {})]
    assert [r["id"] for r in out.records["plans"]] == ["pl_1", "pl_2"]
    assert out.logs == [LogEvent("warning", "record_not_an_object", "plans", 1)]
    assert out.states["plans"] == StreamState()


def test_streams_are_read_in_the_order_asked_each_ending_with_its_checkpoint(
    make_acme: Any, cfg: ResolvedConfig
) -> None:
    acme, _ = make_acme(
        cassette(
            "acme",
            interaction("/v1/plans", json={"data": [{"id": "pl_1"}]}),
            *_orders(("0", [{"id": "ord_1", "updated_at": "2026-02-01T08:00:00Z"}], 1)),
        )
    )
    out = collect(acme.read(cfg, [StreamSelection("plans"), ORDERS], {}))
    assert out.order == ["batch:plans", "state:plans", "batch:orders", "state:orders"]


def test_cursors_that_cannot_be_read_and_a_full_boundary_are_logged(
    make_acme: Any, cfg: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dcs_connector_sdk import state as state_module

    monkeypatch.setattr(state_module, "MAX_BOUNDARY", 1)
    acme, _ = make_acme(
        cassette(
            "acme",
            *_orders(
                (
                    "0",
                    [
                        {"id": "a", "updated_at": "2026-02-01T08:00:00Z"},
                        {"id": "b", "updated_at": "2026-02-01T08:00:00Z"},
                    ],
                    3,
                ),
                ("2", [{"id": "c", "updated_at": "later"}], 3),
            ),
        )
    )
    out = collect(acme.read(cfg, [ORDERS], {}))
    assert len(out.records["orders"]) == 3
    assert out.logs == [
        LogEvent("warning", "cursor_unreadable", "orders", 1),
        LogEvent("warning", "boundary_full", "orders"),
    ]


# -- read: errors -----------------------------------------------------------------------------------------------------


def test_a_read_with_bad_settings_or_an_unknown_stream_is_refused(
    make_acme: Any, cfg: ResolvedConfig
) -> None:
    acme, replay = make_acme()
    with pytest.raises(ConnectorError) as bad:
        list(acme.read(dataclasses.replace(cfg, settings={"start_date": "soon"}), [ORDERS], {}))
    assert bad.value.reason == "invalid_settings"
    with pytest.raises(ConnectorError) as unknown:
        list(acme.read(cfg, [StreamSelection("refunds")], {}))
    assert (unknown.value.reason, unknown.value.stream) == ("invalid_settings", "refunds")
    assert replay.calls == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (404, "not_found"),
        (429, "rate_limited"),
        (503, "vendor_error"),
    ],
)
def test_an_error_answer_ends_the_read_with_its_reason_and_no_checkpoint(
    make_acme: Any, cfg: ResolvedConfig, status: int, reason: str
) -> None:
    page_two = {"updated_since": "1767225600", "until": "1796083200", "offset": "2", "limit": "2"}
    acme, _ = make_acme(
        cassette(
            "acme",
            *_orders(("0", [{"id": "ord_1", "updated_at": "2026-02-01T08:00:00Z"}], 3)),
            interaction(
                "/v1/orders", page_two, status=status, json={"error": "key rzp_live_x is wrong"}, repeat=True
            ),
        )
    )
    events: list[Any] = []
    with pytest.raises(ConnectorError) as caught:
        events.extend(acme.read(cfg, [ORDERS], {}))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == (reason, "orders", status)
    assert "rzp_live_x" not in str(caught.value)
    assert not any(isinstance(e, StateCheckpoint) for e in events)


def test_a_429_with_retry_after_is_retried_on_dlts_session(make_acme: Any, cfg: ResolvedConfig) -> None:
    first = {"updated_since": "1767225600", "until": "1796083200", "offset": "0", "limit": "2"}
    acme, replay = make_acme(
        cassette(
            "acme",
            interaction("/v1/orders", first, status=429, headers={"Retry-After": "0"}),
            *_orders(("0", [{"id": "ord_1", "updated_at": "2026-02-01T08:00:00Z"}], 1)),
        ),
        attempts=3,
    )
    out = collect(acme.read(cfg, [ORDERS], {}))
    assert replay.unplayed() == [] and len(replay.calls) == 2
    assert [r["id"] for r in out.records["orders"]] == ["ord_1"]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"body": "<html>busy</html>", "headers": {"Content-Type": "text/html"}}, "vendor_error"),
        ({"json": {"items": "not a list", "total": 1}}, "vendor_error"),
    ],
)
def test_an_answer_that_is_not_what_the_api_documents_is_a_vendor_error(
    make_acme: Any, cfg: ResolvedConfig, answer: dict[str, Any], reason: str
) -> None:
    acme, _ = make_acme(cassette("acme", interaction("/v1/plans", **answer)))
    with pytest.raises(ConnectorError) as caught:
        collect(acme.read(cfg, [StreamSelection("plans")], {}))
    assert (caught.value.reason, caught.value.stream) == (reason, "plans")


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (requests.ConnectionError("dns"), "unreachable"),
        (ConnectorError("blocked_address"), "blocked_address"),
        (requests.HTTPError("a transport's own error, without an answer"), "vendor_error"),
    ],
)
def test_a_read_that_gets_no_answer_says_so(
    make_acme: Any, cfg: ResolvedConfig, error: Exception, reason: str
) -> None:
    refuse = Refuse(error)
    acme, _ = make_acme(adapter=refuse)
    with pytest.raises(ConnectorError) as caught:
        collect(acme.read(cfg, [StreamSelection("plans")], {}))
    assert (caught.value.reason, caught.value.stream) == (reason, "plans")
    assert refuse.sent == (
        2 if reason == "unreachable" else 1
    )  # a connection error is retried, a refusal never


def test_a_connector_error_says_its_reason_status_and_stream() -> None:
    assert str(ConnectorError("rate_limited", stream="orders", status=429)) == "rate_limited (429) in orders"
    assert str(ConnectorError("unreachable")) == "unreachable"


# -- parameters -------------------------------------------------------------------------------------------------------

MOMENT = datetime(2026, 3, 2, 9, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "kind", "how", "text"),
    [
        (MOMENT, "datetime", "unix", "1772442000"),
        (MOMENT, "datetime", "unix_ms", "1772442000000"),
        (MOMENT, "datetime", "iso", "2026-03-02T09:00:00Z"),
        (MOMENT, "datetime", "date", "2026-03-02"),
        ("2026-03-02T14:30:00+05:30", "datetime", "iso", "2026-03-02T09:00:00Z"),
        ("1772442000", "datetime", "unix", "1772442000"),
        ("cur_42", "string", "raw", "cur_42"),
        (17, "integer", "raw", "17"),
    ],
)
def test_a_cursor_goes_into_the_request_as_the_vendor_wants_it(
    value: Any, kind: Any, how: Any, text: str
) -> None:
    assert format_param(value, kind, how) == text


def test_a_date_time_format_needs_a_date_time() -> None:
    with pytest.raises(ValueError, match="not a date-time"):
        format_param(17, "integer", "unix")


def test_params_without_a_cursor_are_sent_as_written(acme_cls: Any, cfg: ResolvedConfig) -> None:
    from dcs_connector_sdk.rest import RestStream

    acme = acme_cls(requests.Session())
    fixed = RestStream(path="/v1/x", data_selector=None, paginator="single_page", params={"status": "all"})
    assert acme._params(cfg, fixed, StreamState(), MOMENT) == {"status": "all"}
    raw = RestStream(
        path="/v1/x",
        data_selector=None,
        paginator="single_page",
        params={"after": "{start}", "before": "{end}"},
        cursor_kind="string",
    )
    assert acme._params(cfg, raw, StreamState("cur_9"), MOMENT) == {
        "after": "cur_9",
        "before": "2026-03-02T09:00:00Z",
    }


def test_a_stream_without_a_selector_takes_the_body_as_its_records(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    from dcs_connector_sdk.rest import RestStream
    from dcs_connector_sdk.testing import replay_session

    bare = type(
        "Bare",
        (acme_cls,),
        {"STREAMS": {**acme_cls.STREAMS, "plans": RestStream("/v1/plans", None, "single_page")}},
    )
    session, _ = replay_session(
        cassette("acme", interaction("/v1/plans", json=[{"id": "pl_1"}, {"id": "pl_2"}]))
    )
    out = collect(bare(session).read(cfg, [StreamSelection("plans")], {}))
    assert [r["id"] for r in out.records["plans"]] == ["pl_1", "pl_2"]


def test_dlt_never_logs_below_warning_and_sends_no_telemetry(
    make_acme: Any, cfg: ResolvedConfig, cassettes: Path
) -> None:
    """dlt logs request headers at DEBUG and URLs at INFO: the SDK keeps its logger at WARNING."""
    import logging
    import os

    seen: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = seen.append  # type: ignore[method-assign]
    dlt_logger = logging.getLogger("dlt")  # its own handler, never propagated: caplog would not see it
    dlt_logger.setLevel(logging.DEBUG)  # as a stray configuration might
    dlt_logger.addHandler(handler)
    try:
        acme, _ = make_acme(load(cassettes / "acme_orders.json"))
        collect(acme.read(cfg, [ORDERS], {}))
    finally:
        dlt_logger.removeHandler(handler)
    assert dlt_logger.level == logging.WARNING
    assert [r.levelname for r in seen] == []
    assert (
        os.environ["RUNTIME__DLTHUB_TELEMETRY"] == "false" and os.environ["RUNTIME__LOG_LEVEL"] == "WARNING"
    )


def test_numbers_keep_the_text_the_vendor_wrote(make_acme: Any, cfg: ResolvedConfig) -> None:
    from decimal import Decimal

    body = '{"data": [{"id": "pl_1", "price": 1200.50, "units": 3, "big": 1e5, "free": false}]}'
    acme, _ = make_acme(
        cassette("acme", interaction("/v1/plans", body=body, headers={"Content-Type": "application/json"}))
    )
    (record,) = collect(acme.read(cfg, [StreamSelection("plans")], {})).records["plans"]
    assert record == {
        "id": "pl_1",
        "price": Decimal("1200.50"),
        "units": 3,
        "big": Decimal("1E+5"),
        "free": False,
    }
    assert str(record["price"]) == "1200.50"


def test_null_where_the_records_are_is_an_empty_page(make_acme: Any, cfg: ResolvedConfig) -> None:
    acme, _ = make_acme(cassette("acme", interaction("/v1/plans", json={"data": None})))
    out = collect(acme.read(cfg, [StreamSelection("plans")], {}))
    assert out.records["plans"] == [] and len(out.pages["plans"]) == 1


def test_a_batch_says_where_each_kept_record_sat_in_its_page(make_acme: Any, cfg: ResolvedConfig) -> None:
    start = StreamState("2026-03-02T09:00:00Z", frozenset({record_key({"id": "ord_2"}, ["id"])}))
    acme, _ = make_acme(
        cassette(
            "acme",
            *_orders(
                (
                    "0",
                    [
                        {"id": "ord_2", "updated_at": "2026-03-02T09:00:00Z"},
                        {"id": "ord_3", "updated_at": "2026-03-05T10:00:00Z"},
                    ],
                    2,
                ),
                since="1772442000",
            ),
        )
    )
    (batch,) = [e for e in acme.read(cfg, [ORDERS], {"orders": start}) if isinstance(e, RecordBatch)]
    assert [r["id"] for r in batch.records] == ["ord_3"] and batch.positions == (1,)


# ------------------------------------------------------------------------------------------- a search API (§8)
def _search(start: str | None, end: str) -> dict[str, Any]:
    filters = [{"field": "updated_at", "gte": start}] if start is not None else []
    return {"filters": filters, "until": end, "limit": 2, "sort": "updated_at"}


def _searching(acme_cls: Any, **kw: Any) -> Any:
    from dcs_connector_sdk.rest import RestStream

    stream = RestStream(
        "/v1/orders/search",
        "results",
        {"type": "cursor", "cursor_path": "paging.next", "cursor_body_path": "after"},
        cursor_kind="datetime",
        param_format="unix",
        method="POST",
        body=_search,
        **kw,
    )
    return type("Searching", (acme_cls,), {"STREAMS": {**acme_cls.STREAMS, "orders": stream}})


def _found(ids: list[int], after: str | None) -> dict[str, Any]:
    page: dict[str, Any] = {
        "results": [{"id": f"o{i}", "updated_at": f"2026-02-0{i}T00:00:00Z"} for i in ids]
    }
    if after is not None:
        page["paging"] = {"next": after}
    return page


def test_a_search_api_is_read_with_its_body_and_the_next_pages_cursor_in_it(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    from dcs_connector_sdk.testing import replay_session

    first = _search("1767225600", "1796083200")
    tape = cassette(
        "acme",
        interaction("/v1/orders/search", method="POST", request_json=first, json=_found([1, 2], "2")),
        interaction(
            "/v1/orders/search", method="POST", request_json={**first, "after": "2"}, json=_found([3], None)
        ),
    )
    session, replay = replay_session(tape)
    out = collect(
        _searching(acme_cls)(session, clock=lambda: datetime(2026, 12, 1, tzinfo=UTC)).read(cfg, [ORDERS], {})
    )
    assert replay.unplayed() == [] and [r["id"] for r in out.records["orders"]] == ["o1", "o2", "o3"]
    assert out.states["orders"].cursor == "2026-02-03T00:00:00Z"

    # No start date and no cursor: the body asks from the beginning.
    whole = ResolvedConfig(settings={}, auth_type="api_key", credentials=cfg.credentials)
    tape = cassette(
        "acme",
        interaction(
            "/v1/orders/search",
            method="POST",
            request_json=_search(None, "1796083200"),
            json=_found([1], None),
        ),
    )
    session, replay = replay_session(tape)
    out = collect(
        _searching(acme_cls)(session, clock=lambda: datetime(2026, 12, 1, tzinfo=UTC)).read(
            whole, [ORDERS], {}
        )
    )
    assert replay.unplayed() == [] and [r["id"] for r in out.records["orders"]] == ["o1"]


def test_a_page_cap_ends_the_read_before_the_page_the_vendor_would_refuse(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    from dcs_connector_sdk.testing import replay_session

    first = _search("1767225600", "1796083200")
    pages = [
        interaction("/v1/orders/search", method="POST", request_json=first, json=_found([1, 2], "2")),
        interaction(
            "/v1/orders/search", method="POST", request_json={**first, "after": "2"}, json=_found([3, 4], "4")
        ),
    ]
    session, replay = replay_session(cassette("acme", *pages))
    capped = _searching(acme_cls, max_pages=1)(session, clock=lambda: datetime(2026, 12, 1, tzinfo=UTC))
    out = collect(capped.read(cfg, [ORDERS], {}))
    assert len(replay.calls) == 1 and [r["id"] for r in out.records["orders"]] == ["o1", "o2"]
    assert [log.code for log in out.logs] == ["page_cap_reached"]
    assert out.states["orders"].cursor == "2026-02-02T00:00:00Z"  # the next sync goes on from here
    assert out.order[-2:] == ["log:page_cap_reached", "state:orders"]

    # A last page that is the cap's own: nothing more to read, nothing logged.
    session, replay = replay_session(cassette("acme", interaction(
        "/v1/orders/search", method="POST", request_json=first, json=_found([1, 2], None))))  # fmt: skip
    out = collect(
        _searching(acme_cls, max_pages=1)(session, clock=lambda: datetime(2026, 12, 1, tzinfo=UTC)).read(
            cfg, [ORDERS], {}
        )
    )
    assert out.logs == [] and replay.unplayed() == []


# -- an account's own address (ADR-0130) ------------------------------------------------------------------------------
class Seen(Refuse):
    """Records each request's address, then fails it."""

    def __init__(self) -> None:
        super().__init__(requests.ConnectionError())
        self.urls: list[str] = []

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.urls.append(request.url or "")
        return super().send(request, **kwargs)


def _own_address(acme_cls: Any) -> Any:
    spec = dict(acme_cls.SPEC_DOC) | {"auth": [{"type": "oauth2", "provider": "salesforce"}]}
    return type("OwnAddress", (acme_cls,), {"BASE_FROM": "instance_url", "SPEC_DOC": spec})


OAUTH = ResolvedConfig(
    settings={"start_date": "2026-01-01"},
    auth_type="oauth2",
    credentials={"access_token": "at", "instance_url": "https://northwind.my.salesforce.com"},
)


def test_requests_go_to_the_address_the_sign_in_answered(acme_cls: Any) -> None:
    seen = Seen()
    own = _own_address(acme_cls)(requests.Session())  # no retries: each address once
    own.session.mount("https://", seen)
    spec = own.spec()
    assert own.base_for(spec, OAUTH) == "https://northwind.my.salesforce.com"
    assert own.check(OAUTH) == CheckResult(False, "unreachable")
    with pytest.raises(ConnectorError):
        list(own.read(OAUTH, [ORDERS], {}))
    assert [u.split("?")[0] for u in seen.urls] == [
        "https://northwind.my.salesforce.com/v1/me",
        "https://northwind.my.salesforce.com/v1/orders",
    ]
    simulated = dataclasses.replace(OAUTH, base_url="http://simulator:8090/api/acme")
    assert own.base_for(spec, simulated) == "http://simulator:8090/api/acme"  # the deployment's address wins


@pytest.mark.parametrize(
    "credentials",
    [
        {"access_token": "at"},
        {"access_token": "at", "instance_url": "https://evil.test"},
        {"access_token": "at", "instance_url": "https://northwind.my.salesforce.com.evil.test"},
    ],
)
def test_an_address_that_does_not_fit_is_refused_before_any_request(
    acme_cls: Any, credentials: dict[str, str]
) -> None:
    seen = Seen()
    own = _own_address(acme_cls)(requests.Session())  # no retries: each address once
    own.session.mount("https://", seen)
    cfg = dataclasses.replace(OAUTH, credentials=credentials)
    assert own.settings_errors(cfg) == ["/credentials/instance_url: the sign-in's address"]
    assert own.check(cfg) == CheckResult(False, "invalid_settings")
    with pytest.raises(ConnectorError) as exc:
        list(own.read(cfg, [ORDERS], {}))
    assert exc.value.reason == "invalid_settings" and seen.urls == []
    with pytest.raises(ConnectorError):
        own.base_for(own.spec(), cfg)


def test_an_api_key_source_of_a_connector_with_an_own_address_uses_the_base_url(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    own = _own_address(acme_cls)
    doc = dict(own.SPEC_DOC) | {
        "auth": [*acme_cls.SPEC_DOC["auth"][:1], {"type": "oauth2", "provider": "salesforce"}]
    }
    keyed = type("Keyed", (own,), {"SPEC_DOC": doc})()
    assert keyed.base_for(keyed.spec(), cfg) == "https://api.acme.test"
    assert keyed.settings_errors(cfg) == []


def test_no_rest_api_signs_in_with_a_generated_key_pair(acme_cls: Any) -> None:
    """A generated key pair is a database's (Connector Spec v2, ADR-0152): a REST connector offering one refuses it."""
    doc = dict(acme_cls.SPEC_DOC) | {
        "connector_spec_version": "2.0",
        "auth": [*acme_cls.SPEC_DOC["auth"], {"type": "generated_key_pair", "algorithm": "ed25519"}],
    }
    keyed = type("Keyed", (acme_cls,), {"SPEC_DOC": doc})()
    cfg = ResolvedConfig({}, "generated_key_pair", {"private_key": "k"})
    assert keyed.settings_errors(cfg) == ["/auth_type: not offered by the connector"]


SYNC = datetime(2026, 12, 1, tzinfo=UTC)


# -- a filter in a query language or a header (ADR-0130) ---------------------------------------------------------------
def _filtered(acme_cls: Any) -> Any:
    from dcs_connector_sdk.rest import RestStream

    stream = RestStream(
        "/v1/orders",
        "data",
        {"type": "cursor", "cursor_path": "next", "cursor_param": "page_token"},
        params={"per_page": "2"},
        cursor_kind="datetime",
        param_format="iso",
        query=lambda start, end: {
            "q": "SELECT id FROM orders" + (f" WHERE updated_at >= {start}" if start else "")
        },
        request_headers=lambda start, end: {"If-Modified-Since": start} if start else {},
    )
    return type("Filtered", (acme_cls,), {"STREAMS": {**acme_cls.STREAMS, "orders": stream}})


def test_a_filter_goes_into_a_query_and_a_header_built_from_the_start(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    from dcs_connector_sdk.testing import replay_session

    asked = {"per_page": "2", "q": "SELECT id FROM orders WHERE updated_at >= 2026-01-01T00:00:00Z"}
    since = {"If-Modified-Since": "2026-01-01T00:00:00Z"}
    rows = [
        {"id": "o1", "updated_at": "2026-02-01T00:00:00Z"},
        {"id": "o2", "updated_at": "2026-02-02T00:00:00Z"},
    ]
    tape = cassette(
        "acme",
        interaction("/v1/orders", asked, request_headers=since, json={"data": rows[:1], "next": "t2"}),
        interaction(
            "/v1/orders", asked | {"page_token": "t2"}, request_headers=since, json={"data": rows[1:]}
        ),
    )
    session, replay = replay_session(tape)
    out = collect(_filtered(acme_cls)(session, clock=lambda: SYNC).read(cfg, [ORDERS], {}))
    assert replay.unplayed() == [] and [r["id"] for r in out.records["orders"]] == ["o1", "o2"]

    whole = dataclasses.replace(cfg, settings={})  # nothing to start from: no filter at all
    tape = cassette(
        "acme", interaction("/v1/orders", {"per_page": "2", "q": "SELECT id FROM orders"}, json={"data": []})
    )
    session, replay = replay_session(tape)
    filtered = _filtered(acme_cls)(session, clock=lambda: SYNC)
    collect(filtered.read(whole, [ORDERS], {}))
    assert replay.unplayed() == []
    assert filtered._headers(whole, filtered.STREAMS["orders"], StreamState(), SYNC) == {}


@pytest.mark.parametrize("status", [204, 304])
def test_no_content_ends_the_stream_and_keeps_its_cursor(
    acme_cls: Any, cfg: ResolvedConfig, status: int
) -> None:
    from dcs_connector_sdk.testing import replay_session

    before = StreamState("2026-03-01T00:00:00Z", frozenset({"k"}))
    asked = {"per_page": "2", "q": "SELECT id FROM orders WHERE updated_at >= 2026-03-01T00:00:00Z"}
    tape = cassette("acme", interaction("/v1/orders", asked, status=status, body=""))
    session, replay = replay_session(tape)
    out = collect(_filtered(acme_cls)(session, clock=lambda: SYNC).read(cfg, [ORDERS], {"orders": before}))
    assert (
        replay.unplayed() == [] and out.records.get("orders", []) == [] and out.pages.get("orders", []) == []
    )
    assert out.states["orders"] == before


# -- a lookup before a stream, records made from what the vendor sent, a request beside the pages (ADR-0131) -------
def _pairs(acme_cls: Any) -> Any:
    from dcs_connector_sdk.rest import RestStream

    def flat(raw: Any) -> Any:
        if not isinstance(raw.get("pairs"), list):
            raise ValueError("not pairs")
        return {p["k"]: p["v"] for p in raw["pairs"]}

    plans = RestStream("/v1/plans", "data", "single_page", transform=flat)
    return type("Pairs", (acme_cls,), {"STREAMS": {**acme_cls.STREAMS, "plans": plans}})


def test_a_transform_makes_each_record_and_landing_keeps_the_page(acme_cls: Any, cfg: ResolvedConfig) -> None:
    from dcs_connector_sdk.testing import replay_session

    raw = {"data": [{"pairs": [{"k": "id", "v": "p1"}, {"k": "name", "v": "Gold"}]}, 7]}
    session, replay = replay_session(cassette("acme", interaction("/v1/plans", json=raw)))
    out = collect(_pairs(acme_cls)(session, clock=lambda: SYNC).read(cfg, [StreamSelection("plans")], {}))
    assert replay.unplayed() == [] and out.records["plans"] == [{"id": "p1", "name": "Gold"}]
    assert b"pairs" in out.pages["plans"][0].body
    assert [(e.code, e.count) for e in out.logs] == [("record_not_an_object", 1)]
    session, _ = replay_session(cassette("acme", interaction("/v1/plans", json={"data": [{"pairs": "x"}]})))
    with pytest.raises(ConnectorError) as caught:
        collect(_pairs(acme_cls)(session, clock=lambda: SYNC).read(cfg, [StreamSelection("plans")], {}))
    assert (caught.value.reason, caught.value.stream) == ("vendor_error", "plans")


def _looked_up(acme_cls: Any) -> Any:
    import dataclasses as dc

    class LookedUp(acme_cls):  # type: ignore[misc, valid-type]
        def stream_for(self, cfg: ResolvedConfig, name: str) -> Any:
            rest = self.STREAMS[name]
            if name != "plans":
                return rest
            found = self.call(cfg, "GET", "/v1/views", params={"of": "plans"}).json()["id"]
            return dc.replace(rest, path=f"/v1/views/{found}/plans")

    return LookedUp


def test_a_stream_may_ask_the_vendor_first_and_its_refusal_ends_the_stream(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    from dcs_connector_sdk.testing import replay_session

    tape = cassette(
        "acme",
        interaction(
            "/v1/views",
            {"of": "plans"},
            json={"id": "v9"},
            request_headers={"Authorization": "Bearer cassette-key"},
        ),
        interaction("/v1/views/v9/plans", json={"data": [{"id": "p1"}]}),
    )
    session, replay = replay_session(tape)
    out = collect(_looked_up(acme_cls)(session, clock=lambda: SYNC).read(cfg, [StreamSelection("plans")], {}))
    assert replay.unplayed() == [] and out.records["plans"] == [{"id": "p1"}]
    for status, reason in ((403, "forbidden"), (500, "vendor_error")):
        session, _ = replay_session(
            cassette("acme", interaction("/v1/views", {"of": "plans"}, status=status, repeat=True)),
            attempts=1,
        )
        with pytest.raises(ConnectorError) as caught:
            collect(
                _looked_up(acme_cls)(session, clock=lambda: SYNC).read(cfg, [StreamSelection("plans")], {})
            )
        assert (caught.value.reason, caught.value.stream, caught.value.status) == (reason, "plans", status)


def _absent(acme_cls: Any, selector: str) -> Any:
    from dcs_connector_sdk.rest import RestStream

    plans = RestStream("/v1/plans", selector, "single_page", absent_is_empty=True)
    return type("Absent", (acme_cls,), {"STREAMS": {**acme_cls.STREAMS, "plans": plans}})


@pytest.mark.parametrize(
    ("selector", "answer", "records"),
    [
        ("QueryResponse.Plan", {"QueryResponse": {}, "time": "t"}, []),  # the key left out: nothing to send
        ("QueryResponse.Plan", {"QueryResponse": {"Plan": [{"id": "p1"}]}}, [{"id": "p1"}]),
        ("plans", {"time": "t"}, []),
    ],
)
def test_a_records_key_a_vendor_leaves_out_is_an_empty_page(
    acme_cls: Any, cfg: ResolvedConfig, selector: str, answer: Any, records: list[Any]
) -> None:
    from dcs_connector_sdk.testing import replay_session

    session, _ = replay_session(cassette("acme", interaction("/v1/plans", json=answer)))
    out = collect(
        _absent(acme_cls, selector)(session, clock=lambda: SYNC).read(cfg, [StreamSelection("plans")], {})
    )
    assert out.records.get("plans", []) == records


@pytest.mark.parametrize("answer", [{"time": "t"}, {"QueryResponse": "x"}, []])
def test_without_the_object_that_holds_the_records_the_api_changed(
    acme_cls: Any, cfg: ResolvedConfig, answer: Any
) -> None:
    from dcs_connector_sdk.testing import replay_session

    session, _ = replay_session(cassette("acme", interaction("/v1/plans", json=answer)))
    with pytest.raises(ConnectorError) as caught:
        collect(
            _absent(acme_cls, "QueryResponse.Plan")(session, clock=lambda: SYNC).read(
                cfg, [StreamSelection("plans")], {}
            )
        )
    assert caught.value.reason == "vendor_error"


def _answer_status(self: Any, response: requests.Response) -> int:
    """A vendor that answers "slow down" and "not yours" with 200 and an error in the body (ADR-0136)."""
    code = (response.json().get("errors") or [{}])[0].get("code") if response.status_code == 200 else None
    if code == "THROTTLED":
        response.headers["Retry-After"] = "0"
        return 429
    return 403 if code == "DENIED" else int(response.status_code)


def test_a_200_that_means_429_is_retried_and_one_that_means_403_fails(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    graphy = type("Graphy", (acme_cls,), {"answer_status": _answer_status})
    started = datetime(2026, 12, 1, tzinfo=UTC)
    first = {"updated_since": "1767225600", "until": "1796083200", "offset": "0", "limit": "2"}
    busy = interaction("/v1/orders", first, json={"errors": [{"code": "THROTTLED"}]})
    session, replay = replay_session(
        cassette("acme", busy, *_orders(("0", [{"id": "ord_1", "updated_at": "2026-02-01T08:00:00Z"}], 1))),
        attempts=3,
    )
    out = collect(graphy(session, clock=lambda: started).read(cfg, [ORDERS], {}))
    assert [r["id"] for r in out.records["orders"]] == ["ord_1"] and len(replay.calls) == 2

    denied = {"json": {"errors": [{"code": "DENIED"}]}}
    session, _ = replay_session(cassette("acme", interaction("/v1/orders", first, **denied)))
    with pytest.raises(ConnectorError) as caught:
        collect(graphy(session, clock=lambda: started).read(cfg, [ORDERS], {}))
    assert (caught.value.reason, caught.value.status) == ("forbidden", 403)

    session, _ = replay_session(cassette("acme", interaction("/v1/me", repeat=True, **denied)))
    assert graphy(session).check(cfg).reason == "forbidden"
    with pytest.raises(ConnectorError) as caught:
        graphy(session).call(cfg, "GET", "/v1/me")
    assert caught.value.status == 403


def test_a_lookback_reads_restated_records_again_and_never_moves_the_state_back(
    acme_cls: Any, cfg: ResolvedConfig
) -> None:
    """ADR-0138: a stream with a lookback starts each read that long before its state, admits every record from
    there again, and keeps its state when it reads nothing newer."""
    orders = dataclasses.replace(acme_cls.STREAMS["orders"], lookback=timedelta(days=2))
    looking = type("Looking", (acme_cls,), {"STREAMS": {**acme_cls.STREAMS, "orders": orders}})
    started = datetime(2026, 12, 1, tzinfo=UTC)
    since = str(int(datetime(2026, 2, 8, tzinfo=UTC).timestamp()))  # two days before the state
    state = StreamState("2026-02-10T00:00:00Z", frozenset({record_key({"id": "o2"}, ["id"])}))

    def read(*records: dict[str, Any]) -> Any:
        session, replay = replay_session(
            cassette("acme", *_orders(("0", list(records), len(records)), since=since))
        )
        out = collect(looking(session, clock=lambda: started).read(cfg, [ORDERS], {"orders": state}))
        assert replay.unplayed() == []
        return out

    out = read(
        {"id": "o1", "updated_at": "2026-02-08T09:00:00Z"},
        {"id": "o2", "updated_at": "2026-02-10T00:00:00Z"},  # at the state, read before: read again
    )
    assert [r["id"] for r in out.records["orders"]] == ["o1", "o2"]
    assert out.states["orders"] == state  # nothing newer: the state stays
    out = read({"id": "o3", "updated_at": "2026-02-11T00:00:00Z"})
    assert out.states["orders"].cursor == "2026-02-11T00:00:00Z"
    out = read()
    assert out.states["orders"] == state
