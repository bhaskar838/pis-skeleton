"""The Shopify connector against its synthetic cassettes (P4-T7h, ADR-0136), replayed on dlt's retrying session."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests
from requests.adapters import BaseAdapter

from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_shopify import Shopify, ShopifyPages
from dcs_connector_shopify.connector import ORDERS, SHOP_QUERY, _wait_s

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
SHOP = "kesari-naturals.myshopify.com"
PATH = "/admin/api/2026-10/graphql.json"
HEADERS = {"X-Shopify-Access-Token": "cassette-access-token"}
NOW = datetime(2026, 3, 10, tzinfo=UTC)
STREAMS = ("orders", "customers", "products")


def config(shop: str = SHOP, base_url: str | None = None) -> ResolvedConfig:
    return ResolvedConfig(
        settings={"shop": shop}, auth_type="oauth2", credentials={"access_token": "cassette-access-token"},
        base_url=base_url,
    )  # fmt: skip


def read(*tapes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         attempts: int = 2) -> tuple[Collected, list[int], int]:  # fmt: skip
    session, replay = replay_session(*tapes, attempts=attempts)
    events = Shopify(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s) for s in streams], state or {}
    )
    out = collect(events)
    return out, replay.unplayed(), len(replay.calls)


def orders_page(query: str, answer: dict[str, Any], *, after: str | None = None, **kw: Any) -> dict[str, Any]:
    body = {"query": ORDERS, "variables": {"first": 50, "after": after, "query": query}}
    return interaction(PATH, method="POST", request_headers=HEADERS, request_json=body, json=answer, **kw)


def nodes(*ids: str, more: bool = False, cursor: str | None = None) -> dict[str, Any]:
    found = [
        {"id": f"gid://shopify/Order/{i}", "updatedAt": f"2026-03-0{n + 1}T00:00:00Z"}
        for n, i in enumerate(ids)
    ]
    return {"data": {"orders": {"nodes": found, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}}


END = "updated_at:<='2026-03-10T00:00:00Z'"
THROTTLED: dict[str, Any] = {
    "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
    "extensions": {"cost": {"requestedQueryCost": 602, "actualQueryCost": None,
                            "throttleStatus": {"maximumAvailable": 2000.0, "currentlyAvailable": 2.0,
                                               "restoreRate": 100.0}}},
}  # fmt: skip


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_three_streams_read_by_last_change_with_shopifys_sign_in() -> None:
    spec = Shopify().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert {s["cursor_field"] for s in spec["streams"]} == {"updatedAt"}
    assert spec["auth"] == [{"type": "oauth2", "provider": "shopify"}]
    provider = load_providers()["shopify"]
    assert (
        provider.account_host is not None
        and provider.account_host.setting in spec["config_schema"]["properties"]
    )
    assert set(provider.connector_scopes["shopify"]) == set(STREAMS)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "shopify"]
    assert found.load() is Shopify


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_page_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "shopify" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(
        "https://shopify.dev/docs/api/admin-graphql/2026-10/"
    )
    assert scrub_errors(tape) == []


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


@pytest.mark.parametrize(
    "shop", ["kesari.myshopify.com.evil.test", "evil.test", "https://kesari.myshopify.com", ""]
)
def test_only_a_myshopify_address_is_taken(shop: str) -> None:
    assert Shopify().settings_errors(config(shop)) != []
    with pytest.raises(ConnectorError) as caught:
        Shopify.base_for(Shopify().spec(), config(shop))
    assert caught.value.reason == "invalid_settings"


def test_the_shop_is_the_api_address_at_the_pinned_version() -> None:
    spec = Shopify().spec()
    assert Shopify.base_for(spec, config()) == f"https://{SHOP}"
    assert (
        Shopify.base_for(spec, config(base_url="http://sim:8090/api/shopify"))
        == "http://sim:8090/api/shopify"
    )


# ------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_page_after_page(stream: str) -> None:
    out, unplayed, _ = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == [] and len(out.records[stream]) == 3
    assert all(r["id"].startswith("gid://shopify/") for r in out.records[stream])
    assert out.states[stream].cursor == max(r["updatedAt"] for r in out.records[stream])


def test_money_stays_the_text_shopify_wrote() -> None:
    out, _, _ = read(load(CASSETTES / "orders.json"), streams=("orders",))
    totals = {r["name"]: r["totalPriceSet"]["shopMoney"]["amount"] for r in out.records["orders"]}
    assert totals == {"#1001": "1499.00", "#1002": "2598.00", "#1003": "799.00"}


def test_the_next_sync_asks_for_what_changed_since_the_cursor() -> None:
    since = "updated_at:>='2026-02-20T08:15:30Z' AND " + END
    tape = cassette("shopify", orders_page(since, nodes("582002", "582009")))
    state = {"orders": StreamState(cursor="2026-02-20T08:15:30Z")}
    out, unplayed, _ = read(tape, streams=("orders",), state=state)
    assert unplayed == [] and [r["id"][-6:] for r in out.records["orders"]] == ["582002", "582009"]


def test_the_paginator_stops_without_more_or_without_a_cursor() -> None:
    tape = cassette("shopify", orders_page(END, nodes("1", more=True, cursor=None)))
    out, unplayed, calls = read(tape, streams=("orders",))
    assert unplayed == [] and calls == 1 and len(out.records["orders"]) == 1
    pages = ShopifyPages("orders")
    assert pages.after is None and pages.root == "orders"


def test_a_throttled_query_waits_for_the_bucket_and_is_asked_again() -> None:
    tape = cassette("shopify", orders_page(END, THROTTLED), orders_page(END, nodes("1")))
    out, unplayed, calls = read(tape, streams=("orders",), attempts=3)
    assert unplayed == [] and calls == 2 and len(out.records["orders"]) == 1


def test_the_wait_is_the_cost_short_at_the_restore_rate_within_a_minute() -> None:
    assert _wait_s(THROTTLED) == 6  # (602 - 2) / 100
    assert _wait_s({}) == 1 and _wait_s({"extensions": {"cost": {"requestedQueryCost": "x"}}}) == 1
    cost = THROTTLED["extensions"]["cost"] | {"requestedQueryCost": 90_000}
    assert _wait_s({"extensions": {"cost": cost}}) == 60
    assert _wait_s({"extensions": {"cost": cost | {"requestedQueryCost": 1}}}) == 1
    assert _wait_s({"extensions": {"cost": cost | {"requestedQueryCost": 650}}}) == 7  # rounded up


def test_throttling_that_never_ends_fails_the_stream_as_rate_limited() -> None:
    tape = cassette("shopify", orders_page(END, THROTTLED, repeat=True))
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("orders",), attempts=2)
    assert (caught.value.reason, caught.value.stream) == ("rate_limited", "orders")


@pytest.mark.parametrize(
    ("answer", "status", "reason"),
    [
        ({"errors": [{"message": "x", "extensions": {"code": "ACCESS_DENIED"}}]}, 200, "forbidden"),
        ({"errors": [{"message": "Field 'x' doesn't exist"}]}, 200, "vendor_error"),  # a changed API
        ({"errors": "x"}, 200, "vendor_error"),
        ({"errors": "[API] Invalid API key or access token"}, 401, "unauthorized"),
    ],
)
def test_an_error_ends_the_stream_by_reason(answer: dict[str, Any], status: int, reason: str) -> None:
    tape = cassette("shopify", orders_page(END, answer, status=status))
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("orders",), attempts=1)
    assert (caught.value.reason, caught.value.stream) == (reason, "orders")


def test_an_answer_that_is_not_json_is_left_to_the_pages_reader() -> None:
    tape = cassette(
        "shopify",
        orders_page(END, {}, body="<html>maintenance</html>", headers={"Content-Type": "text/html"}),
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("orders",), attempts=1)
    assert caught.value.reason == "vendor_error"


def test_every_stream_in_one_read() -> None:
    tapes = [load(CASSETTES / f"{s}.json") for s in STREAMS]
    out, unplayed, _ = read(*tapes, streams=STREAMS)
    assert unplayed == [] and {s: len(out.records[s]) for s in STREAMS} == dict.fromkeys(STREAMS, 3)


# ------------------------------------------------------------------------------------------------- the check
class Refuse(BaseAdapter):
    def send(self, *args: Any, **kwargs: Any) -> requests.Response:
        raise requests.ConnectionError("no route")

    def close(self) -> None:
        pass


def check_with(*items: dict[str, Any], shop: str = SHOP) -> Any:
    session, _ = replay_session(cassette("shopify", *items), attempts=1)
    return Shopify(session).check(config(shop))


def shop_answer(**kw: Any) -> dict[str, Any]:
    return interaction(PATH, method="POST", request_headers=HEADERS, request_json={"query": SHOP_QUERY}, **kw)


def test_a_check_reads_the_shops_name() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Shopify(session).check(config()).ok and replay.unplayed() == []


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"status": 401, "json": {"errors": "[API] Invalid API key or access token"}}, "unauthorized"),
        ({"json": {"errors": [{"extensions": {"code": "ACCESS_DENIED"}}]}}, "forbidden"),
        ({"json": {"data": {"shop": None}}}, "vendor_error"),
        ({"json": ["not", "an", "object"]}, "vendor_error"),
        ({"body": "<html/>", "headers": {"Content-Type": "text/html"}}, "vendor_error"),
    ],
)
def test_a_check_says_why_it_failed(answer: dict[str, Any], reason: str) -> None:
    assert check_with(shop_answer(**answer)).reason == reason


def test_a_check_with_no_shop_or_no_route() -> None:
    assert check_with(shop_answer(), shop="nope").reason == "invalid_settings"
    session = requests.Session()
    session.mount("https://", Refuse())
    assert Shopify(session).check(config()).reason == "unreachable"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Shopify, config(), CASSETTES, now=NOW) == []
