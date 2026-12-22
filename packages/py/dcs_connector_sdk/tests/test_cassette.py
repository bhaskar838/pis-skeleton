"""Cassettes: parsed strictly, replayed in order, and never holding a real credential (plan D10, ADR-0116)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_sdk.cassette import (
    CassetteError,
    CassetteMissError,
    Recorder,
    ReplayAdapter,
    load,
    parse,
    scrub_errors,
)
from dcs_connector_sdk.testing import cassette, interaction

GOOD: dict[str, Any] = {
    "cassette_version": 1,
    "connector": "acme",
    "synthetic": True,
    "reference": "https://api.acme.test/docs",
    "interactions": [
        {
            "request": {"method": "GET", "path": "/v1/me", "query": {"a": "1"}},
            "response": {"status": 200, "json": {"ok": True}},
        }
    ],
}


def _with(path: str, value: Any) -> dict[str, Any]:
    doc = copy.deepcopy(GOOD)
    node: Any = doc
    *steps, last = path.split("/")
    for step in steps:
        node = node[int(step)] if step.isdigit() else node[step]
    key: Any = int(last) if last.isdigit() else last
    if value is KeyError:
        del node[key]
    else:
        node[key] = value
    return doc


def test_a_cassette_file_loads(cassettes: Path) -> None:
    tape = load(cassettes / "acme_orders.json")
    assert (
        tape.connector == "acme" and tape.synthetic and tape.reference == "https://api.acme.test/docs/orders"
    )
    first = tape.interactions[0]
    assert (first.method, first.path, first.status) == ("GET", "/v1/orders", 200)
    assert first.query["offset"] == "0"
    assert first.response_headers["Content-Type"].startswith("application/json")
    assert json.loads(first.body)["total"] == 5
    assert "body" not in repr(first)


def test_a_json_answer_gets_its_content_type_and_a_body_answer_keeps_its_text() -> None:
    tape = cassette(
        "acme",
        interaction("/a", json={"x": 1}),
        interaction("/b", body="not json", headers={"Content-Type": "text/plain"}),
        interaction("/c", status=204),
    )
    a, b, c = tape.interactions
    assert a.response_headers == {"Content-Type": "application/json"} and a.body == b'{"x": 1}'
    assert b.response_headers == {"Content-Type": "text/plain"} and b.body == b"not json"
    assert c.status == 204 and c.body == b""


def test_a_recorded_cassette_needs_no_reference() -> None:
    doc = _with("synthetic", False)
    del doc["reference"]
    assert parse(doc).reference is None


@pytest.mark.parametrize(
    ("doc", "says"),
    [
        (None, "/cassette_version"),
        (_with("cassette_version", 2), "/cassette_version"),
        (_with("connector", 7), "connector and synthetic"),
        (_with("synthetic", "yes"), "connector and synthetic"),
        (_with("reference", "http://api.acme.test/docs"), "/reference"),
        (_with("reference", KeyError), "/reference"),
        (_with("interactions", []), "/interactions: at least one"),
        (_with("interactions", {"a": 1}), "/interactions: at least one"),
        (_with("interactions/0/request", KeyError), "/interactions/0: request and response"),
        (_with("interactions/0", "GET /"), "/interactions/0: request and response"),
        (_with("interactions/0/request/method", "TRACE"), "/interactions/0/request: a method"),
        (_with("interactions/0/request/path", "v1/me"), "/interactions/0/request: a method"),
        (_with("interactions/0/request/query", {"a": 1}), "/interactions/0/request/query"),
        (_with("interactions/0/request/headers", ["Authorization"]), "/interactions/0/request/headers"),
        (_with("interactions/0/response/status", 700), "/interactions/0/response/status"),
        (_with("interactions/0/response/status", True), "/interactions/0/response/status"),
        (_with("interactions/0/response/json", KeyError), "/interactions/0/response: json or body"),
        (_with("interactions/0/response/body", "and text"), "/interactions/0/response: json or body"),
        (_with("interactions/0/response/headers", {"Retry-After": 5}), "/interactions/0/response/headers"),
        (_with("interactions/0/repeat", "always"), "/interactions/0/repeat"),
    ],
)
def test_a_malformed_cassette_is_refused_with_where(doc: Any, says: str) -> None:
    with pytest.raises(CassetteError, match=says):
        parse(doc)


def test_only_fake_credentials_may_be_kept() -> None:
    tape = cassette(
        "acme",
        interaction("/a", request_headers={"Authorization": "Bearer cassette-key"}),
        interaction("/b", request_headers={"Authorization": "Basic Y2Fzc2V0dGU6"}),  # "cassette:"
        interaction("/c", request_headers={"X-Api-Key": "sk_live_51Hreal"}),
        interaction("/d", request_headers={"Accept": "application/json"}),
    )
    assert scrub_errors(tape) == ["/interactions/2/request/headers/X-Api-Key: not a fake credential"]


# -- replay -----------------------------------------------------------------------------------------------------------


def _session(adapter: ReplayAdapter) -> requests.Session:
    session = requests.Session()
    session.mount("https://", adapter)
    return session


def test_interactions_answer_in_order_once_each_and_repeating_ones_every_time() -> None:
    replay = ReplayAdapter(
        cassette(
            "acme",
            interaction("/v1/items", {"page": "1"}, json={"n": 1}),
            interaction("/v1/items", {"page": "1"}, json={"n": 2}),
            interaction("/v1/ping", json={"pong": True}, repeat=True),
        )
    )
    session = _session(replay)
    assert session.get("https://api.acme.test/v1/items?page=1").json() == {"n": 1}
    assert replay.unplayed() == [1]
    assert session.get("https://api.acme.test/v1/items", params={"page": "1"}).json() == {"n": 2}
    for _ in range(3):
        assert session.get("https://api.acme.test/v1/ping").json() == {"pong": True}
    assert replay.unplayed() == []
    assert replay.calls[0] == ("GET", "/v1/items", {"page": "1"})
    with pytest.raises(CassetteMissError, match=r"GET /v1/items with query keys \['page'\]"):
        session.get("https://api.acme.test/v1/items?page=1")


def test_a_query_must_be_the_same_exactly_and_headers_must_be_among_the_requests() -> None:
    replay = ReplayAdapter(
        cassette(
            "acme",
            interaction("/v1/me", {"a": "1"}, request_headers={"Authorization": "Bearer cassette-key"}),
        )
    )
    session = _session(replay)
    with pytest.raises(CassetteMissError):
        session.get("https://api.acme.test/v1/me?a=1&b=2", headers={"Authorization": "Bearer cassette-key"})
    with pytest.raises(CassetteMissError):
        session.get("https://api.acme.test/v1/me?a=1", headers={"Authorization": "Bearer other"})
    with pytest.raises(CassetteMissError):
        session.post("https://api.acme.test/v1/me?a=1", headers={"Authorization": "Bearer cassette-key"})
    answer = session.get("https://api.acme.test/v1/me?a=1", headers={"authorization": "Bearer cassette-key"})
    assert answer.status_code == 200 and answer.reason == "cassette" and answer.json() == {}
    assert answer.headers["content-type"] == "application/json"
    assert answer.url == "https://api.acme.test/v1/me?a=1"


def test_a_miss_never_shows_header_values_or_query_values() -> None:
    replay = ReplayAdapter(cassette("acme", interaction("/v1/me")))
    with pytest.raises(CassetteMissError) as caught:
        _session(replay).get(
            "https://api.acme.test/v1/me?token=s3cret", headers={"Authorization": "Bearer s3cret"}
        )
    assert "s3cret" not in str(caught.value)
    replay.close()


def test_a_request_body_must_be_the_one_named_whatever_its_key_order() -> None:
    from dcs_connector_sdk.cassette import ReplayAdapter, canonical_json, request_body

    tape = cassette(
        "acme",
        interaction("/v1/search", method="POST", request_json={"q": "a", "after": "2"}, json={"page": 2}),
        interaction("/v1/search", method="POST", request_json={"q": "a"}, json={"page": 1}),
        interaction("/v1/search", method="POST", json={"page": "any"}),  # names no body: answers any
    )
    replay = ReplayAdapter(tape)
    first = request_body(b'{ "q" : "a" }')
    assert first == canonical_json({"q": "a"})
    assert replay.match("POST", "/v1/search", {}, {}, first).body == b'{"page": 1}'
    assert (
        replay.match("POST", "/v1/search", {}, {}, request_body('{"after":"2","q":"a"}')).body
        == b'{"page": 2}'
    )
    assert replay.match("POST", "/v1/search", {}, {}, request_body("not json")).body == b'{"page": "any"}'
    assert request_body(None) is None and request_body(b"") is None
    assert replay.bodies == [first, canonical_json({"after": "2", "q": "a"}), None]


def test_a_recording_keeps_the_exchange_and_nothing_real() -> None:
    """P4-Q1: a recorder in front of the vendor writes the exchange as a cassette: the fake credentials in place of
    the ones sent, the store's address replaced wherever it shows, only the response headers named."""
    store = "http://127.0.0.1:8091"
    vendor = cassette(
        "shop",
        interaction(
            "/wp-json/wc/v3/orders",
            {"page": "1"},
            json=[{"id": 7, "_links": {"self": [{"href": f"{store}/wp-json/wc/v3/orders/7"}]}}],
            headers={
                "X-WP-TotalPages": "1",
                "Link": f'<{store}/wp-json/wc/v3/orders?page=1>; rel="last"',
                "Set-Cookie": "session=real",
            },
        ),
        interaction("/wp-json/wc/v3/orders", {"page": "2"}, method="POST", request_json={"note": store}),
        interaction("/wp-json/wc/v3/ping", status=204),
        interaction("/wp-json/wc/v3/text", body="<html>busy</html>", status=503),
    )
    recorder = Recorder(
        headers={"Authorization": "Basic Y2Fzc2V0dGU6Y2Fzc2V0dGU="},
        replace={store: "https://kesari.example.com"},
        keep_headers=("Content-Type", "X-WP-TotalPages", "Link"),
        inner=ReplayAdapter(vendor),
    )
    session = requests.Session()
    session.mount("http://", recorder)
    session.get(f"{store}/wp-json/wc/v3/orders", params={"page": "1"}, auth=("ck_real", "cs_real"))
    session.post(f"{store}/wp-json/wc/v3/orders", params={"page": "2"}, json={"note": store})
    session.get(f"{store}/wp-json/wc/v3/ping")
    session.get(f"{store}/wp-json/wc/v3/text")
    doc = recorder.cassette("shop", "https://woocommerce.github.io/woocommerce-rest-api-docs/")
    text = json.dumps(doc)
    assert "127.0.0.1" not in text and "real" not in text and "Set-Cookie" not in text
    first, second, third, fourth = doc["interactions"]
    assert first["request"] == {
        "method": "GET",
        "path": "/wp-json/wc/v3/orders",
        "query": {"page": "1"},
        "headers": {"Authorization": "Basic Y2Fzc2V0dGU6Y2Fzc2V0dGU="},
    }
    assert first["response"]["headers"]["X-WP-TotalPages"] == "1"
    assert first["response"]["json"][0]["_links"]["self"][0]["href"].startswith("https://kesari.example.com/")
    assert second["request"]["json"] == {"note": "https://kesari.example.com"}
    assert third["response"] == {"status": 204, "headers": {}}
    assert fourth["response"]["body"] == "<html>busy</html>"
    tape = parse(doc)
    assert not tape.synthetic and scrub_errors(tape) == []
    assert "reference" not in recorder.cassette("shop")
    recorder.close()
