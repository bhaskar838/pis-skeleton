"""The Zendesk connector against its synthetic cassettes (P4-T7m, ADR-0143), replayed on dlt's retrying session."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_zendesk import ExportPages, Zendesk, export_start

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
HEADERS = {
    "Authorization": "Basic " + base64.b64encode(b"cassette@example.com/token:cassette-token").decode()
}
PATH = "/api/v2/incremental/tickets/cursor"


def config(subdomain: Any = "kesari") -> ResolvedConfig:
    return ResolvedConfig(
        settings={"subdomain": subdomain} if subdomain is not None else {}, auth_type="api_key_pair",
        credentials={"email": "cassette@example.com", "api_token": "cassette-token"},
    )  # fmt: skip


def read(*tapes: Cassette, state: dict[str, StreamState] | None = None) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(
        Zendesk(session, clock=lambda: NOW).read(config(), [StreamSelection("tickets")], state or {})
    )
    return out, replay.unplayed()


def test_the_spec_reads_tickets_with_an_agents_api_token() -> None:
    spec = Zendesk().spec()
    assert [s["name"] for s in spec["streams"]] == ["tickets"]
    assert [a["type"] for a in spec["auth"]] == ["api_key_pair"]
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "zendesk"]
    assert found.load() is Zendesk


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_token(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "zendesk" and tape.synthetic and scrub_errors(tape) == []
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"tickets", "check"}


def test_the_subdomain_is_the_address() -> None:
    assert Zendesk.base_for(Zendesk().spec(), config("kesari")) == "https://kesari.zendesk.com"
    simulated = ResolvedConfig({"subdomain": "kesari"}, "api_key_pair", {}, base_url="http://sim/api/zendesk")
    assert Zendesk.base_for(Zendesk().spec(), simulated) == "http://sim/api/zendesk"
    with pytest.raises(ConnectorError) as caught:
        Zendesk.base_for(Zendesk().spec(), config(None))
    assert caught.value.reason == "invalid_settings"


def test_a_first_sync_exports_two_years_and_follows_the_cursor_to_the_end() -> None:
    out, unplayed = read(load(CASSETTES / "tickets.json"))
    assert unplayed == [] and [t["id"] for t in out.records["tickets"]] == [527, 528, 529]
    assert out.states["tickets"].cursor == "2026-03-09T05:15:00Z"
    assert export_start(None, "1773100800") == {"start_time": str(1773100800 - 60 - 730 * 86400)}


def test_the_next_sync_starts_at_the_cursor_never_within_the_last_minute() -> None:
    assert export_start("1773100790", "1773100800") == {"start_time": "1773100740"}
    since = int(datetime(2026, 3, 9, 5, 15, tzinfo=UTC).timestamp())
    done = {"tickets": [], "end_of_stream": True}
    tape = cassette(
        "zendesk",
        interaction(PATH, {"per_page": "1000", "start_time": str(since)}, request_headers=HEADERS, json=done),
    )
    out, unplayed = read(tape, state={"tickets": StreamState("2026-03-09T05:15:00Z")})
    assert unplayed == [] and out.records.get("tickets", []) == []


def test_an_answer_without_a_cursor_ends_the_export() -> None:
    tape = cassette("zendesk", interaction(PATH, {"per_page": "1000", "start_time": "1773100740"},
                                           json={"tickets": [], "end_of_stream": False}))  # fmt: skip
    _, unplayed = read(tape, state={"tickets": StreamState("2026-03-10T00:00:00Z")})
    assert unplayed == [] and ExportPages().cursor is None


def test_a_refused_token_ends_the_stream() -> None:
    tape = cassette("zendesk", interaction(PATH, {"per_page": "1000", "start_time": "1773100740"}, status=401,
                                           json={"error": "Couldn't authenticate you"}))  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, state={"tickets": StreamState("2026-03-10T00:00:00Z")})
    assert caught.value.reason == "unauthorized"


def test_a_check_reads_the_signed_in_user() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Zendesk(session).check(config()).ok and replay.unplayed() == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Zendesk, config(), CASSETTES, now=NOW) == []
