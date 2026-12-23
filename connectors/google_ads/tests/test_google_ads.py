"""The Google Ads connector against its synthetic cassettes (P4-T7j, ADR-0138), replayed on dlt's retrying session."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_google_ads import GoogleAds, customer_id, query_for, with_zeros
from dcs_connector_google_ads.connector import API
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
HEADERS = {"Authorization": "Bearer cassette-access-token"}
PATH = f"/{API}/customers/1234567890/googleAds:search"
STREAM = StreamSelection("ad_performance")


def config(customer: str | None = "123-456-7890", manager: str | None = None) -> ResolvedConfig:
    settings = ({"customer_id": customer} if customer else {}) | (
        {"login_customer_id": manager} if manager else {}
    )
    return ResolvedConfig(
        settings=settings, auth_type="oauth2", credentials={"access_token": "cassette-access-token"}
    )


def read(
    *tapes: Cassette, state: dict[str, StreamState] | None = None, attempts: int = 2
) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=attempts)
    out = collect(GoogleAds(session, clock=lambda: NOW).read(config(), [STREAM], state or {}))
    return out, replay.unplayed()


def search(start: str, answer: dict[str, Any], **kw: Any) -> dict[str, Any]:
    body = dict(query_for(start, "2026-03-10"))
    return interaction(PATH, method="POST", request_headers=HEADERS, request_json=body, json=answer, **kw)


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_each_ads_day_after_googles_sign_in() -> None:
    spec = GoogleAds().spec()
    (stream,) = spec["streams"]
    assert stream["name"] == "ad_performance" and stream["cursor_field"] == "segments.date"
    assert stream["primary_key"] == ["segments.date", "adGroup.id", "adGroupAd.ad.id"]
    assert spec["auth"] == [{"type": "oauth2", "provider": "google"}] and spec["rate_limit"]["scope"] == "app"
    google = load_providers()["google"]
    assert google.connector_scopes["google_ads"]["ad_performance"] == (
        "https://www.googleapis.com/auth/adwords",
    )
    assert google.authorize_params == {"access_type": "offline", "prompt": "consent"} and google.pkce


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "google_ads"]
    assert found.load() is GoogleAds


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "google_ads" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"ad_performance", "check"}


IDS = [
    ("123-456-7890", "1234567890"),
    ("1234567890", "1234567890"),
    (" 123-4567890 ", "1234567890"),
    ("12-345", None),
]


@pytest.mark.parametrize(("given", "found"), [*IDS, (None, None)])
def test_a_customer_id_is_ten_digits_with_or_without_dashes(given: Any, found: str | None) -> None:
    assert customer_id(given) == found


def test_settings_name_the_account_and_a_manager_goes_in_its_header() -> None:
    assert "/settings/customer_id: a Google Ads customer ID (ten digits)" in GoogleAds().settings_errors(
        config(None)
    )
    assert GoogleAds().settings_errors(config()) == []
    assert GoogleAds().headers(config(manager="987-654-3210"))["login-customer-id"] == "9876543210"
    assert "login-customer-id" not in GoogleAds().headers(config())
    with pytest.raises(ConnectorError) as caught:
        GoogleAds().stream_for(config(None), "ad_performance")
    assert caught.value.reason == "invalid_settings"


# ------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_reads_a_year_of_days_page_after_page() -> None:
    out, unplayed = read(load(CASSETTES / "ad_performance.json"))
    rows = out.records["ad_performance"]
    assert unplayed == [] and len(rows) == 5
    assert out.states["ad_performance"].cursor == "2026-03-09"
    assert "BETWEEN '2025-03-10' AND '2026-03-10'" in query_for(None, "2026-03-10")["query"]


def test_metrics_proto3_left_out_are_written_back_as_zero() -> None:
    out, _ = read(load(CASSETTES / "ad_performance.json"))
    quiet = out.records["ad_performance"][4]["metrics"]
    assert quiet == {"impressions": "4980", "clicks": "0", "costMicros": "0", "conversions": "0",
                     "conversionsValue": "0"}  # fmt: skip
    assert with_zeros({"segments": {"date": "2026-03-01"}})["metrics"]["clicks"] == "0"


def test_each_sync_reads_the_last_30_days_again_as_google_counts_conversions_late() -> None:
    """ADR-0138: from 30 days before the cursor; a row read before is admitted again; the cursor never moves back."""
    restated = {"segments": {"date": "2026-03-09"}, "adGroup": {"id": "3001"}, "adGroupAd": {"ad": {"id": "4001"}},
                "metrics": {"conversions": 5.0}}  # fmt: skip
    tape = cassette("google_ads", search("2026-02-07", {"results": [restated]}))
    state = {"ad_performance": StreamState("2026-03-09")}
    out, unplayed = read(tape, state=state)
    assert unplayed == [] and len(out.records["ad_performance"]) == 1
    assert out.states["ad_performance"].cursor == "2026-03-09"


def test_a_day_without_rows_is_an_empty_page() -> None:
    tape = cassette("google_ads", search("2026-02-07", {"fieldMask": "segments.date"}))
    out, unplayed = read(tape, state={"ad_performance": StreamState("2026-03-09")})
    assert unplayed == [] and out.records.get("ad_performance", []) == []
    assert out.states["ad_performance"].cursor == "2026-03-09"


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthorized"), (403, "forbidden"), (429, "rate_limited")]
)
def test_a_refused_search_ends_the_stream_by_reason(status: int, reason: str) -> None:
    error = {"error": {"code": status, "message": "x", "status": "PERMISSION_DENIED"}}
    tape = cassette("google_ads", search("2026-02-07", error, status=status))
    with pytest.raises(ConnectorError) as caught:
        read(tape, state={"ad_performance": StreamState("2026-03-09")}, attempts=1)
    assert (caught.value.reason, caught.value.stream) == (reason, "ad_performance")


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_lists_the_accounts_the_sign_in_reaches() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert GoogleAds(session).check(config()).ok and replay.unplayed() == []
    refused = interaction(
        f"/{API}/customers:listAccessibleCustomers", status=401, json={"error": {"code": 401}}
    )
    session, _ = replay_session(cassette("google_ads", refused))
    assert GoogleAds(session).check(config()).reason == "unauthorized"


def test_each_row_is_keyed_by_its_day_ad_group_and_ad() -> None:
    out, _ = read(load(CASSETTES / "ad_performance.json"))
    assert [r["rowKey"] for r in out.records["ad_performance"]][:2] == [
        "2026-03-08~3001~4001",
        "2026-03-08~3001~4002",
    ]


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(GoogleAds, config(), CASSETTES, now=NOW) == []
