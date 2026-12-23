"""The Klaviyo connector against its synthetic cassettes (P4-T7l, ADR-0142), replayed on dlt's retrying session."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from dcs_connector_klaviyo import Klaviyo, flattened
from dcs_connector_klaviyo.connector import PROFILE_FIELDS, REVISION
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
OAUTH = ResolvedConfig({}, "oauth2", {"access_token": "cassette-access-token"})
KEY = "pk_cassette" + "0" * 24
HEADERS = {
    "Authorization": "Bearer cassette-access-token",
    "revision": REVISION,
    "Accept": "application/vnd.api+json",
}


def read(*tapes: Cassette, state: dict[str, StreamState] | None = None) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(Klaviyo(session, clock=lambda: NOW).read(OAUTH, [StreamSelection("profiles")], state or {}))
    return out, replay.unplayed()


def test_the_spec_reads_profiles_by_oauth_or_a_private_key() -> None:
    spec = Klaviyo().spec()
    assert [s["name"] for s in spec["streams"]] == ["profiles"]
    assert [a["type"] for a in spec["auth"]] == ["oauth2", "api_key"]
    klaviyo = load_providers()["klaviyo"]
    assert (
        klaviyo.pkce
        and klaviyo.client_auth == "basic"
        and klaviyo.token_url.startswith("https://a.klaviyo.com/")
    )
    assert klaviyo.connector_scopes["klaviyo"]["profiles"] == ("profiles:read",)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "klaviyo"]
    assert found.load() is Klaviyo


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "klaviyo" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_the_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"profiles", "check"}


def test_a_key_signs_in_as_klaviyo_asks_and_must_look_like_one() -> None:
    keyed = ResolvedConfig({}, "api_key", {"api_key": KEY})
    assert Klaviyo().headers(keyed)["Authorization"] == f"Klaviyo-API-Key {KEY}"
    assert Klaviyo().settings_errors(keyed) == []
    bad = ResolvedConfig({}, "api_key", {"api_key": "sk_x"})
    assert "/credentials/api_key: a Klaviyo private API key (pk_)" in Klaviyo().settings_errors(bad)
    assert Klaviyo().headers(OAUTH)["revision"] == REVISION


def test_profiles_page_by_the_next_link_with_their_attributes_beside_their_ids() -> None:
    out, unplayed = read(load(CASSETTES / "profiles.json"))
    rows = out.records["profiles"]
    assert unplayed == [] and len(rows) == 3 and out.states["profiles"].cursor == "2026-03-02T07:45:00+00:00"
    assert rows[0]["id"] == "01HQ0000000000000000000001" and rows[0]["location"] == {"country": "India"}


def test_the_next_sync_asks_for_what_changed_after_the_cursor() -> None:
    since = "2026-03-02T07:45:00Z"
    query = {"filter": f"greater-than(updated,{since})", "sort": "updated", "page[size]": "100",
             "fields[profile]": PROFILE_FIELDS}  # fmt: skip
    tape = cassette("klaviyo", interaction("/api/profiles", query, request_headers=HEADERS,
                                           json={"data": [], "links": {"next": None}}))  # fmt: skip
    out, unplayed = read(tape, state={"profiles": StreamState(since)})
    assert unplayed == [] and out.records.get("profiles", []) == []


def test_a_resource_without_attributes_is_a_changed_api() -> None:
    with pytest.raises(ValueError, match="attributes"):
        flattened({"id": "1", "type": "profile"})
    query = {"sort": "updated", "page[size]": "100", "fields[profile]": PROFILE_FIELDS}
    tape = cassette("klaviyo", interaction("/api/profiles", query, json={"data": [{"id": "1"}], "links": {}}))
    with pytest.raises(ConnectorError) as caught:
        read(tape)
    assert caught.value.reason == "vendor_error"


def test_a_check_reads_one_profile() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Klaviyo(session).check(OAUTH).ok and replay.unplayed() == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Klaviyo, OAUTH, CASSETTES, now=NOW) == []
