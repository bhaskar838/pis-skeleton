"""The LinkedIn Ads connector against its synthetic cassettes (P4-T7j3, ADR-0140), replayed on dlt's retrying
session. LinkedIn approves DCS's app for the Advertising API before any call, so nothing is recorded yet (P4-Q3)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import pytest
import requests

from dcs_connector_linkedin_ads import AnalyticsWindows, LinkedInAds, account_id, analytics_query, element_row
from dcs_connector_linkedin_ads.connector import VERSION
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, ReplayAdapter, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
HEADERS = {"Authorization": "Bearer cassette-access-token", "Linkedin-Version": VERSION,
           "X-Restli-Protocol-Version": "2.0.0"}  # fmt: skip
STREAM = StreamSelection("creative_analytics")
ACCOUNT = "512345678"


def config(account: str | None = ACCOUNT) -> ResolvedConfig:
    settings = {"ad_account_id": account} if account else {}
    return ResolvedConfig(
        settings=settings, auth_type="oauth2", credentials={"access_token": "cassette-access-token"}
    )


def read(*tapes: Cassette, state: dict[str, StreamState] | None = None) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(LinkedInAds(session, clock=lambda: NOW).read(config(), [STREAM], state or {}))
    return out, replay.unplayed()


def lookup(**answer: Any) -> dict[str, Any]:
    body = answer or {"json": {"id": int(ACCOUNT), "currency": "INR"}}
    return interaction(f"/rest/adAccounts/{ACCOUNT}", request_headers=HEADERS, **body)


def window(first: date, last: date, elements: list[dict[str, Any]]) -> dict[str, Any]:
    query = dict(parse_qsl(analytics_query(ACCOUNT, first, last)))
    return interaction("/rest/adAnalytics", query, request_headers=HEADERS, json={"elements": elements})


def day(d: date, creative: str = "1", **metrics: Any) -> dict[str, Any]:
    span = {"year": d.year, "month": d.month, "day": d.day}
    return {"dateRange": {"start": span, "end": span}, "pivotValues": [f"urn:li:sponsoredCreative:{creative}"],
            **metrics}  # fmt: skip


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_each_ads_day_after_linkedins_sign_in_which_waits_for_approval() -> None:
    spec = LinkedInAds().spec()
    (stream,) = spec["streams"]
    assert (stream["name"], stream["cursor_field"], stream["primary_key"]) == ("creative_analytics", "date",
                                                                                ["date", "creative"])  # fmt: skip
    linkedin = load_providers()["linkedin"]
    assert spec["auth"] == [{"type": "oauth2", "provider": "linkedin"}]
    assert linkedin.vendor_approval and linkedin.refresh == "rotating"
    assert linkedin.connector_scopes["linkedin_ads"]["creative_analytics"] == ("r_ads", "r_ads_reporting")


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "linkedin_ads"]
    assert found.load() is LinkedInAds


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "linkedin_ads" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"creative_analytics", "check"}


@pytest.mark.parametrize(
    ("given", "found"),
    [
        ("512345678", "512345678"),
        ("urn:li:sponsoredAccount:512345678", "512345678"),
        ("x1", None),
        (None, None),
    ],
)
def test_an_ad_account_is_its_digits(given: Any, found: str | None) -> None:
    assert account_id(given) == found


def test_settings_name_the_ad_account() -> None:
    assert "/settings/ad_account_id: a LinkedIn ad account ID (its digits)" in LinkedInAds().settings_errors(
        config(None)
    )
    assert LinkedInAds().settings_errors(config()) == []
    with pytest.raises(ConnectorError) as caught:
        LinkedInAds().stream_for(config(None), "creative_analytics")
    assert caught.value.reason == "invalid_settings"


# ------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_reads_a_year_30_days_a_request() -> None:
    out, unplayed = read(load(CASSETTES / "creative_analytics.json"))
    rows = out.records["creative_analytics"]
    assert unplayed == [] and len(rows) == 3 and out.states["creative_analytics"].cursor == "2026-03-09"
    assert [(r["date"], r["creative"], r["currency"]) for r in rows][1] == (
        "2026-03-08", "urn:li:sponsoredCreative:731000002", "INR"
    )  # fmt: skip
    assert rows[1]["clicks"] == 0 and rows[1]["externalWebsiteConversions"] == 0  # left out: zero
    assert rows[0]["rowKey"] == "2026-03-08~urn:li:sponsoredCreative:731000001"


class Addresses(ReplayAdapter):
    """Replays, and keeps each address as sent."""

    sent: list[str]

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        self.sent.append(request.url or "")
        return super().send(request, *args, **kwargs)


def test_the_address_keeps_restlis_syntax_and_encodes_the_urn() -> None:
    tape = cassette("linkedin_ads", lookup(), window(date(2026, 2, 9), date(2026, 3, 10), []))
    session, _ = replay_session(tape, attempts=1)
    adapter = Addresses(tape)
    adapter.sent = []
    session.mount("https://", adapter)
    collect(LinkedInAds(session, clock=lambda: NOW).read(config(), [STREAM], {"creative_analytics": StreamState(
        "2026-03-11")}))  # fmt: skip
    analytics = adapter.sent[1]
    assert "dateRange=(start:(year:2026,month:2,day:9),end:(year:2026,month:3,day:10))" in analytics
    assert "accounts=List(urn%3Ali%3AsponsoredAccount%3A512345678)" in analytics


def test_each_sync_reads_the_last_30_days_again() -> None:
    tape = cassette("linkedin_ads", lookup(), window(date(2026, 2, 7), date(2026, 3, 9), [day(date(2026, 3, 9))]),
                    window(date(2026, 3, 10), date(2026, 3, 10), []))  # fmt: skip
    out, unplayed = read(tape, state={"creative_analytics": StreamState("2026-03-09")})
    assert unplayed == [] and len(out.records["creative_analytics"]) == 1
    assert out.states["creative_analytics"].cursor == "2026-03-09"
    assert AnalyticsWindows().account == ""


@pytest.mark.parametrize(
    ("answer", "reason"),
    [({"json": {"id": 1}}, "vendor_error"), ({"status": 401, "json": {"status": 401}}, "unauthorized")],
)
def test_an_account_without_its_currency_or_a_refused_token_ends_the_stream(
    answer: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ConnectorError) as caught:
        read(cassette("linkedin_ads", lookup(**answer)))
    assert (caught.value.reason, caught.value.stream) == (reason, "creative_analytics")


def test_an_element_without_its_day_is_a_changed_api() -> None:
    tape = cassette(
        "linkedin_ads", lookup(), window(date(2026, 3, 10), date(2026, 3, 10), [{"pivotValues": []}])
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, state={"creative_analytics": StreamState("2026-04-09")})
    assert caught.value.reason == "vendor_error"
    kept = element_row("INR")(day(date(2026, 1, 2), impressions=5))
    assert (kept["clicks"], kept["impressions"], kept["date"]) == (0, 5, "2026-01-02")
    assert element_row("INR")({**day(date(2026, 1, 2)), "pivotValues": None})["creative"] == ""


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_reads_the_ad_account() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert LinkedInAds(session).check(config()).ok and replay.unplayed() == []
    assert LinkedInAds().check(config(None)).reason == "invalid_settings"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(LinkedInAds, config(), CASSETTES, now=NOW) == []
