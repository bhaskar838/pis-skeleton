"""The WooCommerce connector against cassettes recorded from a store on DCS's build server (P4-T7h, P4-Q1,
ADR-0136), replayed on dlt's retrying session."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests
from requests.adapters import BaseAdapter

from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_woocommerce import WooCommerce, WooPages
from dcs_connector_woocommerce.connector import CUSTOMER_FIELDS, ORDER_FIELDS, PRODUCT_FIELDS

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("orders", "customers", "products")
STORE = "https://shop.kesari-naturals.example"
KEY = "ck_cassette" + "0" * 32
SECRET = "cs_cassette" + "0" * 32
AUTH = {"Authorization": "Basic " + base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()}
RECORDED_AT = datetime(
    2026, 12, 23, tzinfo=UTC
)  # the recording's sync start: modified_before in its requests
END = "2026-12-23T00:00:00Z"
ASKED = {*ORDER_FIELDS.split(","), *CUSTOMER_FIELDS.split(","), *PRODUCT_FIELDS.split(",")}


def config(url: Any = STORE, key: str | None = KEY, secret: str | None = SECRET) -> ResolvedConfig:
    credentials = ({"consumer_key": key} if key else {}) | ({"consumer_secret": secret} if secret else {})
    return ResolvedConfig(
        settings={"url": url} if url is not None else {}, auth_type="api_key_pair", credentials=credentials
    )


def read(*tapes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         attempts: int = 2) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*tapes, attempts=attempts)
    events = WooCommerce(session, clock=lambda: RECORDED_AT).read(
        config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def orders_query(**over: str) -> dict[str, str]:
    base = {"per_page": "100", "orderby": "modified", "order": "asc", "dates_are_gmt": "true",
            "modified_before": END, "_fields": ORDER_FIELDS}  # fmt: skip
    return base | over


def order(n: int, modified: str) -> dict[str, Any]:
    return {
        "id": n,
        "number": str(n),
        "status": "processing",
        "currency": "INR",
        "date_modified_gmt": modified,
    }


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_three_streams_customers_read_whole_at_a_typed_host() -> None:
    spec = WooCommerce().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert {s["name"]: s["cursor_field"] for s in spec["streams"]} == {
        "orders": "date_modified_gmt",
        "customers": None,  # the store filters customers by nothing that changes
        "products": "date_modified_gmt",
    }
    assert [a["type"] for a in spec["auth"]] == ["api_key_pair"] and spec["hosts"] == ["url"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "woocommerce"]
    assert found.load() is WooCommerce


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_a_recording_with_only_the_fake_key(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "woocommerce" and not tape.synthetic
    assert scrub_errors(tape) == []
    assert all(i.headers == AUTH for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_the_check_and_a_refused_key() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check", "check_refused"}


@pytest.mark.parametrize(
    ("cfg", "error"),
    [
        (config(key="ck_short"), "/credentials/consumer_key: a WooCommerce consumer key"),
        (config(secret="nope"), "/credentials/consumer_secret: a WooCommerce consumer secret"),
        (config(key=None), "/credentials/consumer_key: required"),
        (config(url="not an address"), "/settings: the address"),
    ],
)
def test_settings_and_keys_are_checked_before_anything_is_sent(cfg: ResolvedConfig, error: str) -> None:
    assert error in WooCommerce().settings_errors(cfg)
    assert WooCommerce().settings_errors(config()) == []


@pytest.mark.parametrize("url", ["http://shop.example.com", "https://", "https://x.example?a=1", 7])
def test_only_an_https_store_address_is_reached(url: Any) -> None:
    with pytest.raises(ConnectorError) as caught:
        WooCommerce.base_for(WooCommerce().spec(), config(url))
    assert caught.value.reason == "invalid_settings"
    assert WooCommerce.base_for(WooCommerce().spec(), config(STORE + "/")) == STORE
    simulated = ResolvedConfig({"url": STORE}, "api_key_pair", {}, base_url="http://sim:8090/api/woocommerce")
    assert WooCommerce.base_for(WooCommerce().spec(), simulated) == "http://sim:8090/api/woocommerce"


# ------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_recording(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == [] and out.records[stream]
    newest = max(r["date_modified_gmt"] for r in out.records[stream])
    assert out.states[stream].cursor == (None if stream == "customers" else newest)
    assert all(set(r) <= ASKED for r in out.records[stream])  # only what _fields asked for


def test_no_address_reaches_dcs() -> None:
    out, _ = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    for records in out.records.values():
        assert not any(k in r for r in records for k in ("billing", "shipping", "meta_data", "customer_note"))


def test_the_next_sync_asks_for_what_changed_since_the_cursor() -> None:
    since = "2026-12-22T06:00:00Z"
    tape = cassette(
        "woocommerce",
        interaction("/wp-json/wc/v3/orders", orders_query(modified_after=since), request_headers=AUTH,
                    json=[order(11, "2026-12-22T06:00:00"), order(12, "2026-12-22T07:30:00")],
                    headers={"X-WP-TotalPages": "1"}),
    )  # fmt: skip
    before = StreamState("2026-12-22T06:00:00", frozenset({record_key(order(11, ""), ["id"])}))
    out, unplayed = read(tape, streams=("orders",), state={"orders": before})
    assert unplayed == [] and [r["id"] for r in out.records["orders"]] == [12]
    assert out.states["orders"].cursor == "2026-12-22T07:30:00"


def test_pages_follow_the_total_and_a_page_without_it_is_the_last() -> None:
    tape = cassette(
        "woocommerce",
        interaction("/wp-json/wc/v3/orders", orders_query(), json=[order(1, "2026-12-22T01:00:00")],
                    headers={"X-WP-TotalPages": "2"}),
        interaction("/wp-json/wc/v3/orders", orders_query(page="2"), json=[order(2, "2026-12-22T02:00:00")],
                    headers={"X-WP-TotalPages": "2"}),
    )  # fmt: skip
    out, unplayed = read(tape, streams=("orders",))
    assert unplayed == [] and [r["id"] for r in out.records["orders"]] == [1, 2]
    tape = cassette("woocommerce", interaction("/wp-json/wc/v3/orders", orders_query(), json=[]))
    out, unplayed = read(tape, streams=("orders",))
    assert unplayed == [] and out.records.get("orders", []) == []
    assert WooPages().page == 1


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthorized"), (403, "forbidden"), (404, "not_found")]
)
def test_a_refused_list_ends_the_stream_by_reason(status: int, reason: str) -> None:
    answer = {"code": "woocommerce_rest_cannot_view", "message": "x", "data": {"status": status}}
    tape = cassette(
        "woocommerce", interaction("/wp-json/wc/v3/orders", orders_query(), status=status, json=answer)
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("orders",), attempts=1)
    assert (caught.value.reason, caught.value.stream) == (reason, "orders")


# ------------------------------------------------------------------------------------------------- the check
class Refuse(BaseAdapter):
    def send(self, *args: Any, **kwargs: Any) -> requests.Response:
        raise requests.ConnectionError("no route")

    def close(self) -> None:
        pass


def test_a_check_lists_one_order_and_a_key_the_store_does_not_know_is_unauthorized() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert WooCommerce(session).check(config()).ok and replay.unplayed() == []
    session, replay = replay_session(load(CASSETTES / "check_refused.json"))
    assert WooCommerce(session).check(config()).reason == "unauthorized" and replay.unplayed() == []


def test_a_check_with_no_address_asks_nothing_and_one_out_of_reach_says_so() -> None:
    assert WooCommerce().check(config(url=None)).reason == "invalid_settings"
    session = requests.Session()
    session.mount("https://", Refuse())
    assert WooCommerce(session).check(config()).reason == "unreachable"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert (
        contract_test.run(WooCommerce, config(), CASSETTES, now=RECORDED_AT) == []
    )  # its recordings' moment
