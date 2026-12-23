"""The Freshdesk connector against its synthetic cassettes (P4-T7m, ADR-0143), replayed on dlt's retrying session."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_freshdesk import Freshdesk, tickets_since
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
HEADERS = {"Authorization": "Basic " + base64.b64encode(b"cassette-api-key:X").decode()}
LIST = {"order_by": "updated_at", "order_type": "asc", "per_page": "100"}


def config(domain: Any = "kesari", start: str | None = None) -> ResolvedConfig:
    settings = ({"domain": domain} if domain is not None else {}) | ({"start_date": start} if start else {})
    return ResolvedConfig(settings=settings, auth_type="api_key", credentials={"api_key": "cassette-api-key"})


def read(*tapes: Cassette, state: dict[str, StreamState] | None = None, cfg: ResolvedConfig | None = None
         ) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(
        Freshdesk(session, clock=lambda: NOW).read(cfg or config(), [StreamSelection("tickets")], state or {})
    )
    return out, replay.unplayed()


def test_the_spec_reads_tickets_with_an_api_key_at_a_helpdesks_address() -> None:
    spec = Freshdesk().spec()
    assert [s["name"] for s in spec["streams"]] == ["tickets"] and [a["type"] for a in spec["auth"]] == [
        "api_key"
    ]
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "freshdesk"]
    assert found.load() is Freshdesk


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_key(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "freshdesk" and tape.synthetic and scrub_errors(tape) == []
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"tickets", "check"}


def test_the_helpdesk_is_the_address() -> None:
    assert Freshdesk.base_for(Freshdesk().spec(), config("Kesari")) == "https://kesari.freshdesk.com"
    simulated = ResolvedConfig({"domain": "kesari"}, "api_key", {}, base_url="http://sim/api/freshdesk")
    assert Freshdesk.base_for(Freshdesk().spec(), simulated) == "http://sim/api/freshdesk"
    for wrong in ("kesari.freshdesk.com", "-x", None):
        with pytest.raises(ConnectorError) as caught:
            Freshdesk.base_for(Freshdesk().spec(), config(wrong))
        assert caught.value.reason == "invalid_settings"


def test_a_first_sync_reads_two_years_page_by_the_link_header() -> None:
    out, unplayed = read(load(CASSETTES / "tickets.json"))
    assert unplayed == [] and [t["id"] for t in out.records["tickets"]] == [101, 102, 103]
    assert out.states["tickets"].cursor == "2026-03-08T07:30:00Z"
    assert tickets_since(None, "2026-03-10T00:00:00Z") == {"updated_since": "2024-03-10T00:00:00Z"}


def test_the_next_sync_and_a_start_date_name_their_own_start() -> None:
    since = "2026-03-08T07:30:00Z"
    tape = cassette("freshdesk", interaction("/api/v2/tickets", {**LIST, "updated_since": since},
                                             request_headers=HEADERS, json=[]))  # fmt: skip
    out, unplayed = read(tape, state={"tickets": StreamState(since)})
    assert unplayed == [] and out.records.get("tickets", []) == []
    tape = cassette("freshdesk", interaction("/api/v2/tickets", {**LIST, "updated_since": "2025-06-01T00:00:00Z"},
                                             json=[]))  # fmt: skip
    _, unplayed = read(tape, cfg=config(start="2025-06-01"))
    assert unplayed == []


def test_a_refused_key_ends_the_stream() -> None:
    body = {
        "description": "Authentication failure",
        "errors": [{"code": "invalid_credentials", "message": "x"}],
    }
    tape = cassette("freshdesk", interaction("/api/v2/tickets", {**LIST, "updated_since": "2024-03-10T00:00:00Z"},
                                             status=401, json=body))  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape)
    assert caught.value.reason == "unauthorized"


def test_a_check_reads_the_keys_agent() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Freshdesk(session).check(config()).ok and replay.unplayed() == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Freshdesk, config(), CASSETTES, now=NOW) == []
