"""The Amazon Seller connector against its synthetic cassettes (P4-T7i, ADR-0137), replayed on dlt's retrying
session. Amazon approves DCS's app before any call, so nothing is recorded yet (P4-Q3)."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_amazon_seller import AmazonSeller, orders_window
from dcs_connector_amazon_seller.connector import INCLUDED, ORDERS
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
TOKEN = "Atza|cassette-access-token"
HEADERS = {"x-amz-access-token": TOKEN, "user-agent": "DCS-PIS/1.0 (Language=Python)"}


def config(region: str | None = None, base_url: str | None = None) -> ResolvedConfig:
    return ResolvedConfig(
        settings={"region": region} if region else {}, auth_type="oauth2", credentials={"access_token": TOKEN},
        base_url=base_url,
    )  # fmt: skip


def read(
    *tapes: Cassette, state: dict[str, StreamState] | None = None, attempts: int = 2
) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=attempts)
    events = AmazonSeller(session, clock=lambda: NOW).read(config(), [StreamSelection("orders")], state or {})
    return collect(events), replay.unplayed()


def refusal(status: int, code: str) -> dict[str, Any]:
    return {"status": status, "json": {"errors": [{"code": code, "message": "x", "details": ""}]}}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_orders_by_last_change_after_amazons_sign_in() -> None:
    spec = AmazonSeller().spec()
    assert [s["name"] for s in spec["streams"]] == ["orders"] and spec["streams"][0][
        "cursor_field"
    ] == "lastUpdatedTime"
    assert spec["auth"] == [{"type": "oauth2", "provider": "amazon"}]
    assert spec["rate_limit"] == {
        "strategy": "fixed",
        "default_rps": 0.0056,
        "burst": 20,
        "scope": "credential",
    }
    amazon = load_providers()["amazon"]
    assert amazon.vendor_approval and amazon.app_id_param == "application_id"
    assert "selling_partner_id" in amazon.from_callback


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "amazon_seller"]
    assert found.load() is AmazonSeller


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_the_model_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "amazon_seller" and tape.synthetic
    assert tape.reference is not None and "selling-partner-api-models" in tape.reference
    assert scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"orders", "check"}


@pytest.mark.parametrize(
    ("region", "host"),
    [(None, "sellingpartnerapi-eu"), ("eu", "sellingpartnerapi-eu"), ("na", "sellingpartnerapi-na"),
     ("fe", "sellingpartnerapi-fe")],
)  # fmt: skip
def test_the_regions_endpoint_serves_the_seller(region: str | None, host: str) -> None:
    assert AmazonSeller.base_for(AmazonSeller().spec(), config(region)) == f"https://{host}.amazon.com"


def test_an_unknown_region_is_refused_and_the_simulator_answers_for_any() -> None:
    assert AmazonSeller().settings_errors(config("mars")) != []
    with pytest.raises(ConnectorError) as caught:
        AmazonSeller.base_for(AmazonSeller().spec(), config("mars"))
    assert caught.value.reason == "invalid_settings"
    assert AmazonSeller.base_for(AmazonSeller().spec(), config(base_url="http://sim/api/amazon_seller")) == (
        "http://sim/api/amazon_seller"
    )


# ------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_reads_two_years_to_two_minutes_before_it_started_page_after_page() -> None:
    out, unplayed = read(load(CASSETTES / "orders.json"))
    assert unplayed == [] and len(out.records["orders"]) == 4
    assert out.states["orders"].cursor == "2026-03-09T06:40:00Z"
    assert orders_window(None, "2026-03-10T00:00:00Z") == {
        "lastUpdatedAfter": "2024-03-09T23:58:00Z",
        "lastUpdatedBefore": "2026-03-09T23:58:00Z",
    }


def test_no_buyer_or_address_is_asked_for() -> None:
    assert set(INCLUDED.split(",")) == {"PROCEEDS", "FULFILLMENT"}
    out, _ = read(load(CASSETTES / "orders.json"))
    assert not any("buyer" in r or "recipient" in r for r in out.records["orders"])


def test_the_next_sync_asks_for_what_changed_since_the_cursor() -> None:
    since = "2026-03-09T06:40:00Z"
    newest = {"orderId": "403-4567890-7720456", "lastUpdatedTime": since}
    later = {"orderId": "403-5678901-7720567", "lastUpdatedTime": "2026-03-09T20:00:00Z"}
    asked = {
        "includedData": INCLUDED,
        "maxResultsPerPage": "100",
        **orders_window(since, "2026-03-10T00:00:00Z"),
    }
    tape = cassette("amazon_seller", interaction(ORDERS, asked, request_headers=HEADERS,
                                                 json={"orders": [newest, later]}))  # fmt: skip
    before = StreamState(since, frozenset({record_key(newest, ["orderId"])}))
    out, unplayed = read(tape, state={"orders": before})
    assert unplayed == [] and [r["orderId"] for r in out.records["orders"]] == [later["orderId"]]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (refusal(403, "Unauthorized"), "unauthorized"),  # a token Amazon refused: the worker refreshes it
        (refusal(403, "AccessDenied"), "forbidden"),
        ({"status": 403, "body": "<html/>", "headers": {"Content-Type": "text/html"}}, "forbidden"),
        ({"status": 403, "json": {"errors": []}}, "forbidden"),
        (refusal(400, "InvalidInput"), "vendor_error"),
    ],
)
def test_a_refused_search_ends_the_stream_by_reason(answer: dict[str, Any], reason: str) -> None:
    asked = {
        "includedData": INCLUDED,
        "maxResultsPerPage": "100",
        **orders_window(None, "2026-03-10T00:00:00Z"),
    }
    tape = cassette("amazon_seller", interaction(ORDERS, asked, **answer))
    with pytest.raises(ConnectorError) as caught:
        read(tape, attempts=1)
    assert (caught.value.reason, caught.value.stream) == (reason, "orders")


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_asks_for_one_order_of_the_last_day() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert AmazonSeller(session, clock=lambda: NOW).check(config()).ok and replay.unplayed() == []


def test_a_check_with_a_refused_token_says_unauthorized() -> None:
    asked = {"lastUpdatedAfter": "2026-03-09T00:00:00Z", "maxResultsPerPage": "1"}
    session, _ = replay_session(
        cassette("amazon_seller", interaction(ORDERS, asked, **refusal(403, "Unauthorized")))
    )
    assert AmazonSeller(session, clock=lambda: NOW).check(config()).reason == "unauthorized"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(AmazonSeller, config(), CASSETTES, now=NOW) == []
