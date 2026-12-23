"""The GA4 connector against its synthetic cassettes (P4-T7k, ADR-0141), replayed on dlt's retrying session."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_google_analytics_4 import (
    GoogleAnalytics4,
    ReportPages,
    named_row,
    property_id,
    report_body,
)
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
PROP = "312345678"
STREAM = StreamSelection("traffic_daily")


def config(prop: str | None = PROP, base_url: str | None = None) -> ResolvedConfig:
    return ResolvedConfig(settings={"property_id": prop} if prop else {}, auth_type="oauth2",
                          credentials={"access_token": "cassette-access-token"}, base_url=base_url)  # fmt: skip


def read(*tapes: Cassette, state: dict[str, StreamState] | None = None, cfg: ResolvedConfig | None = None
         ) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(GoogleAnalytics4(session, clock=lambda: NOW).read(cfg or config(), [STREAM], state or {}))
    return out, replay.unplayed()


def lookup(**answer: Any) -> dict[str, Any]:
    body = answer or {"json": {"currencyCode": "INR"}}
    return interaction(f"/v1beta/properties/{PROP}", request_headers=HEADERS, **body)


def report(start: str, answer: dict[str, Any], **over: Any) -> dict[str, Any]:
    body = {**report_body(start, "2026-03-10"), **over}
    return interaction(f"/v1beta/properties/{PROP}:runReport", method="POST", request_headers=HEADERS,
                       request_json=body, json=answer)  # fmt: skip


def row(day: str = "20260309") -> dict[str, Any]:
    dims = [day, "google", "organic", "(organic)", "mobile"]
    return {"dimensionValues": [{"value": v} for v in dims], "metricValues": [{"value": "1"}] * 7}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_aggregated_traffic_and_says_so() -> None:
    spec = GoogleAnalytics4().spec()
    (stream,) = spec["streams"]
    assert stream["name"] == "traffic_daily" and stream["description"].startswith(
        "Aggregated, not visits or events"
    )
    assert spec["auth"] == [{"type": "oauth2", "provider": "google"}]
    scopes = load_providers()["google"].connector_scopes["google_analytics_4"]["traffic_daily"]
    assert scopes == ("https://www.googleapis.com/auth/analytics.readonly",)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "google_analytics_4"]
    assert found.load() is GoogleAnalytics4


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "google_analytics_4" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"traffic_daily", "check"}


def test_a_property_is_its_digits_and_the_settings_name_one() -> None:
    assert property_id("properties/312345678") == property_id(" 312345678 ") == PROP
    assert property_id("ga-1") is None
    assert "/settings/property_id: a GA4 property ID (its digits)" in GoogleAnalytics4().settings_errors(
        config(None)
    )
    with pytest.raises(ConnectorError) as caught:
        GoogleAnalytics4().stream_for(config(None), "traffic_daily")
    assert caught.value.reason == "invalid_settings"


# ------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_reads_a_year_page_after_page_with_the_propertys_currency() -> None:
    out, unplayed = read(load(CASSETTES / "traffic_daily.json"))
    rows = out.records["traffic_daily"]
    assert unplayed == [] and len(rows) == 5 and out.states["traffic_daily"].cursor == "2026-03-09"
    assert rows[0]["date"] == "2026-03-08" and rows[0]["currency"] == "INR"
    assert rows[0]["sessionSource"] == "google" and rows[0]["totalRevenue"] == "46470.5"
    assert rows[0]["rowKey"] == "2026-03-08~google~organic~(organic)~mobile"


def test_each_sync_reads_the_last_3_days_again() -> None:
    tape = cassette("google_analytics_4", lookup(), report("2026-03-06", {"rows": [row()], "rowCount": 1}))
    out, unplayed = read(tape, state={"traffic_daily": StreamState("2026-03-09")})
    assert unplayed == [] and len(out.records["traffic_daily"]) == 1
    assert out.states["traffic_daily"].cursor == "2026-03-09"


def test_a_report_without_rows_or_a_count_ends_its_pages() -> None:
    tape = cassette("google_analytics_4", lookup(), report("2026-03-06", {"rowCount": 0}))
    out, unplayed = read(tape, state={"traffic_daily": StreamState("2026-03-09")})
    assert unplayed == [] and out.records.get("traffic_daily", []) == []
    tape = cassette("google_analytics_4", lookup(), report("2026-03-06", {"rows": [row()]}))  # no rowCount
    out, unplayed = read(tape, state={"traffic_daily": StreamState("2026-03-09")})
    assert unplayed == [] and len(out.records["traffic_daily"]) == 1
    assert ReportPages().read == 0


def test_a_row_that_is_not_the_report_asked_for_is_a_changed_api() -> None:
    with pytest.raises(ValueError, match="not the report"):
        named_row("INR")({"dimensionValues": [{"value": "x"}], "metricValues": []})
    tape = cassette(
        "google_analytics_4", lookup(), report("2026-03-06", {"rows": [row("2026-03-09")], "rowCount": 1})
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, state={"traffic_daily": StreamState("2026-03-09")})
    assert caught.value.reason == "vendor_error"


@pytest.mark.parametrize(
    ("answer", "reason"),
    [({"json": {"displayName": "x"}}, "vendor_error"), ({"status": 403, "json": {"error": {}}}, "forbidden")],
)
def test_a_property_without_its_currency_or_out_of_reach_ends_the_stream(
    answer: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ConnectorError) as caught:
        read(cassette("google_analytics_4", lookup(**answer)))
    assert (caught.value.reason, caught.value.stream) == (reason, "traffic_daily")


def test_the_simulator_serves_the_admin_read_at_the_same_path() -> None:
    """At the simulator, the property's read goes to its address with the Admin API's own path."""
    tape = cassette("google_analytics_4", lookup(), report("2026-03-06", {"rowCount": 0}))
    _, unplayed = read(tape, state={"traffic_daily": StreamState("2026-03-09")},
                         cfg=config(base_url="https://sim.example"))  # fmt: skip
    assert unplayed == []


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_reads_the_propertys_report_metadata() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert GoogleAnalytics4(session).check(config()).ok and replay.unplayed() == []
    assert GoogleAnalytics4().check(config(None)).reason == "invalid_settings"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(GoogleAnalytics4, config(), CASSETTES, now=NOW) == []
