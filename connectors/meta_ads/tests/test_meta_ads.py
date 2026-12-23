"""The Meta Ads connector against its synthetic cassettes (P4-T7j2, ADR-0139), replayed on dlt's retrying session."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_meta_ads import MetaAds, MetaPages, account_id, insights_query, kept_row
from dcs_connector_meta_ads.connector import FIELDS, GRAPH, _wait_s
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
PATH = f"/{GRAPH}/act_1234567890/insights"
STREAM = StreamSelection("ad_insights")
BASE = {"level": "ad", "time_increment": "1", "fields": FIELDS, "limit": "500"}


def config(account: str | None = "1234567890") -> ResolvedConfig:
    settings = {"ad_account_id": account} if account else {}
    return ResolvedConfig(
        settings=settings, auth_type="oauth2", credentials={"access_token": "cassette-access-token"}
    )


def read(
    *tapes: Cassette, state: dict[str, StreamState] | None = None, attempts: int = 2
) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=attempts)
    out = collect(MetaAds(session, clock=lambda: NOW).read(config(), [STREAM], state or {}))
    return out, replay.unplayed()


def insights(since: str, **kw: Any) -> dict[str, Any]:
    return interaction(PATH, {**BASE, **insights_query(since, "2026-03-10")}, request_headers=HEADERS, **kw)


def error(code: int, status: int = 400, headers: dict[str, str] | None = None) -> dict[str, Any]:
    body = {"error": {"message": "x", "type": "OAuthException", "code": code, "fbtrace_id": "A1"}}
    return {"status": status, "json": body, **({"headers": headers} if headers else {})}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_each_ads_day_after_metas_sign_in_and_a_long_lived_token() -> None:
    spec = MetaAds().spec()
    (stream,) = spec["streams"]
    assert (stream["name"], stream["cursor_field"], stream["primary_key"]) == ("ad_insights", "date_start",
                                                                                ["date_start", "ad_id"])  # fmt: skip
    meta = load_providers()["meta"]
    assert spec["auth"] == [{"type": "oauth2", "provider": "meta"}]
    assert (
        meta.exchange_grant == "fb_exchange_token"
        and meta.refresh == "none"
        and meta.access_lifetime_s == 5184000
    )
    assert meta.connector_scopes["meta_ads"]["ad_insights"] == ("ads_read",)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "meta_ads"]
    assert found.load() is MetaAds


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "meta_ads" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"ad_insights", "check"}


@pytest.mark.parametrize(
    ("given", "found"),
    [("1234567890", "act_1234567890"), ("act_1234567890", "act_1234567890"), (" 98765 ", "act_98765"),
     ("act_x", None), (None, None)],
)  # fmt: skip
def test_an_ad_account_is_its_digits_with_or_without_act(given: Any, found: str | None) -> None:
    assert account_id(given) == found


def test_settings_name_the_ad_account() -> None:
    assert (
        "/settings/ad_account_id: a Meta ad account ID (its digits, act_ allowed)"
        in MetaAds().settings_errors(config(None))
    )
    assert MetaAds().settings_errors(config()) == []
    with pytest.raises(ConnectorError) as caught:
        MetaAds().stream_for(config(None), "ad_insights")
    assert caught.value.reason == "invalid_settings"


# ------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_reads_a_year_of_days_page_after_page() -> None:
    out, unplayed = read(load(CASSETTES / "ad_insights.json"))
    rows = out.records["ad_insights"]
    assert unplayed == [] and len(rows) == 4 and out.states["ad_insights"].cursor == "2026-03-09"
    assert json.loads(insights_query(None, "2026-03-10")["time_range"]) == {
        "since": "2025-03-10",
        "until": "2026-03-10",
    }


def test_purchases_are_counted_once_and_missing_metrics_are_zero() -> None:
    out, _ = read(load(CASSETTES / "ad_insights.json"))
    rows = out.records["ad_insights"]
    assert [(r["purchases"], r["purchase_value"]) for r in rows] == [
        ("6", "11994.00"), ("0", "0"), ("3", "4497.00"), ("4", "7996.00")
    ]  # fmt: skip
    assert rows[3]["clicks"] == "0" and rows[0]["rowKey"] == "2026-03-08~120213000000001"
    odd = kept_row({"actions": [{"action_type": "purchase", "value": "n/a"}, "x"], "action_values": "x"})
    assert (odd["purchases"], odd["purchase_value"], odd["rowKey"]) == ("0", "0", "~")


def test_each_sync_reads_the_last_28_days_again() -> None:
    tape = cassette(
        "meta_ads", insights("2026-02-09", json={"data": [{"date_start": "2026-03-09", "ad_id": "1"}]})
    )
    out, unplayed = read(tape, state={"ad_insights": StreamState("2026-03-09")})
    assert unplayed == [] and len(out.records["ad_insights"]) == 1
    assert out.states["ad_insights"].cursor == "2026-03-09"


def test_paging_stops_without_next_or_without_a_cursor() -> None:
    answer = {
        "data": [{"date_start": "2026-03-09", "ad_id": "1"}],
        "paging": {"next": "https://x", "cursors": {}},
    }
    tape = cassette("meta_ads", insights("2026-02-09", json=answer))
    out, unplayed = read(tape, state={"ad_insights": StreamState("2026-03-09")})
    assert unplayed == [] and len(out.records["ad_insights"]) == 1
    assert MetaPages().after is None


# ------------------------------------------------------------------------------------------------- errors
def usage(minutes: Any) -> dict[str, str]:
    value = {
        "1234567890": [
            {"type": "ads_insights", "call_count": 100, "estimated_time_to_regain_access": minutes}
        ]
    }
    return {"X-Business-Use-Case-Usage": json.dumps(value)}


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (error(190), "unauthorized"),  # a token Meta refused
        (error(10, 403), "forbidden"),
        (error(200), "forbidden"),
        (error(100), "vendor_error"),
        ({"status": 400, "body": "<html/>", "headers": {"Content-Type": "text/html"}}, "vendor_error"),
        ({"status": 500, "json": {}}, "vendor_error"),
    ],
)
def test_a_refused_read_ends_the_stream_by_reason(answer: dict[str, Any], reason: str) -> None:
    tape = cassette("meta_ads", insights("2026-02-09", **answer))
    with pytest.raises(ConnectorError) as caught:
        read(tape, state={"ad_insights": StreamState("2026-03-09")}, attempts=1)
    assert (caught.value.reason, caught.value.stream) == (reason, "ad_insights")


def test_a_rate_limit_is_a_429_asked_again_after_metas_wait() -> None:
    """The wait itself is ``_wait_s``'s; the replayed session caps every wait at nothing."""
    tape = cassette(
        "meta_ads",
        insights("2026-02-09", **error(80000, headers=usage(0))),
        insights("2026-02-09", json={"data": []}),
    )
    out, unplayed = read(tape, state={"ad_insights": StreamState("2026-03-09")}, attempts=3)
    assert unplayed == [] and out.records.get("ad_insights", []) == []


def response(headers: dict[str, str]) -> requests.Response:
    r = requests.Response()
    r.headers.update(headers)
    return r


def test_the_wait_is_metas_estimate_within_a_minute_and_an_hour() -> None:
    assert _wait_s(response(usage(3))) == 180
    assert _wait_s(response(usage(0.2))) == 60
    assert _wait_s(response(usage(500))) == 3600
    assert _wait_s(response({})) == 60
    assert _wait_s(response({"X-Business-Use-Case-Usage": "not json"})) == 60
    assert _wait_s(response({"X-Business-Use-Case-Usage": '{"1": 5}'})) == 60


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_reads_the_ad_accounts_name() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert MetaAds(session).check(config()).ok and replay.unplayed() == []
    refused = interaction(
        f"/{GRAPH}/act_1234567890", {"fields": "id,name,currency,timezone_name"}, **error(190)
    )
    session, _ = replay_session(cassette("meta_ads", refused))
    assert MetaAds(session).check(config()).reason == "unauthorized"
    assert MetaAds().check(config(None)).reason == "invalid_settings"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(MetaAds, config(), CASSETTES, now=NOW) == []
