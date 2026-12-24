"""The Search Console connector against its synthetic cassettes (P4-T7k, ADR-0141), replayed on dlt's retrying
session."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from dcs_connector_google_search_console import GoogleSearchConsole, RowPages, named_row, query_body
from dcs_connector_google_search_console.connector import ROWS
from dcs_connector_google_search_console.countries import COUNTRIES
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
SITE = "sc-domain:kesari-naturals.example"
STREAM = StreamSelection("search_performance")


def config(site: str | None = SITE) -> ResolvedConfig:
    settings = {"site_url": site} if site else {}
    return ResolvedConfig(
        settings=settings, auth_type="oauth2", credentials={"access_token": "cassette-access-token"}
    )


def read(*tapes: Cassette, state: dict[str, StreamState] | None = None) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(GoogleSearchConsole(session, clock=lambda: NOW).read(config(), [STREAM], state or {}))
    return out, replay.unplayed()


def search(start: str, answer: dict[str, Any], **over: Any) -> dict[str, Any]:
    path = f"/webmasters/v3/sites/{quote(SITE, safe='')}/searchAnalytics/query"
    body = {**query_body(start, "2026-03-10"), **over}
    return interaction(path, method="POST", request_headers=HEADERS, request_json=body, json=answer)


def row(n: int = 0) -> dict[str, Any]:
    return {"keys": ["2026-03-09", f"q{n}", "https://kesari-naturals.example/", "ind", "MOBILE"], "clicks": 1,
            "impressions": 2, "ctr": 0.5, "position": 3.0}  # fmt: skip


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_aggregated_top_rows_and_says_so() -> None:
    spec = GoogleSearchConsole().spec()
    (stream,) = spec["streams"]
    assert stream["name"] == "search_performance" and stream["description"].startswith("Aggregated top rows")
    scopes = load_providers()["google"].connector_scopes["google_search_console"]["search_performance"]
    assert scopes == ("https://www.googleapis.com/auth/webmasters.readonly",)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "google_search_console"]
    assert found.load() is GoogleSearchConsole


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "google_search_console" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"search_performance", "check"}


@pytest.mark.parametrize("site", ["sc-domain:kesari-naturals.example", "https://www.example.com/",
                                  "http://example.com/shop/"])  # fmt: skip
def test_a_domain_or_an_address_property_is_taken(site: str) -> None:
    assert GoogleSearchConsole().settings_errors(config(site)) == []
    assert "%3A" in GoogleSearchConsole().stream_for(config(site), "search_performance").path


@pytest.mark.parametrize("site", ["example.com", "https://www.example.com", "sc-domain:x"])
def test_anything_else_is_refused(site: str) -> None:
    assert GoogleSearchConsole().settings_errors(config(site)) != []
    with pytest.raises(ConnectorError) as caught:
        GoogleSearchConsole().stream_for(config(site), "search_performance")
    assert caught.value.reason == "invalid_settings"


# ------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_reads_16_months_of_final_data() -> None:
    out, unplayed = read(load(CASSETTES / "search_performance.json"))
    rows = out.records["search_performance"]
    assert unplayed == [] and len(rows) == 3 and out.states["search_performance"].cursor == "2026-03-07"
    assert rows[2]["clicks"] == 0 and rows[0]["query"] == "saffron face oil" and rows[0]["country"] == "ind"
    assert query_body(None, "2026-03-10")["startDate"] == "2024-11-09"


def test_a_full_page_asks_for_the_next() -> None:
    full = [row(i) for i in range(ROWS)]
    tape = cassette("google_search_console", search("2026-03-06", {"rows": full}),
                    search("2026-03-06", {"rows": [row(ROWS)]}, startRow=ROWS))  # fmt: skip
    out, unplayed = read(tape, state={"search_performance": StreamState("2026-03-09")})
    assert unplayed == [] and len(out.records["search_performance"]) == ROWS + 1
    assert RowPages().start == 0


def test_no_rows_is_an_empty_read_and_the_cursor_stays() -> None:
    tape = cassette("google_search_console", search("2026-03-06", {"responseAggregationType": "byProperty"}))
    out, unplayed = read(tape, state={"search_performance": StreamState("2026-03-09")})
    assert unplayed == [] and out.states["search_performance"].cursor == "2026-03-09"


def test_a_row_that_is_not_the_query_asked_for_is_a_changed_api() -> None:
    with pytest.raises(ValueError, match="not the query"):
        named_row({"keys": ["2026-03-09"]})
    assert named_row(row())["rowKey"] == "2026-03-09~q0~https://kesari-naturals.example/~ind~MOBILE"


def test_a_country_has_its_two_letter_code_beside_googles_own() -> None:
    """ADR-0165: what the CBM holds; ISO 3166-1 has 249 countries, and Kosovo's code is not one of its own."""
    assert len(COUNTRIES) == 250 and len(set(COUNTRIES.values())) == 250
    assert all(re.fullmatch(r"[a-z]{3}=[A-Z]{2}", f"{three}={two}") for three, two in COUNTRIES.items())
    assert [COUNTRIES[c] for c in ("ind", "are", "gbr", "deu", "che", "zaf")] == [
        "IN",
        "AE",
        "GB",
        "DE",
        "CH",
        "ZA",
    ]
    assert (named_row(row())["country"], named_row(row())["countryCode"]) == ("ind", "IN")
    unknown = {**row(), "keys": ["2026-03-09", "q", "https://kesari-naturals.example/", "zzz", "MOBILE"]}
    assert named_row(unknown)["countryCode"] is None


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_lists_the_sites() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert GoogleSearchConsole(session).check(config()).ok and replay.unplayed() == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(GoogleSearchConsole, config(), CASSETTES, now=NOW) == []
