"""The Pipedrive connector against its synthetic cassettes (P4-T7c, ADR-0130), replayed on dlt's retrying session."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_pipedrive import INCREMENTAL, LIMIT, Pipedrive
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("deals", "persons", "organizations", "activities", "products", "pipelines", "stages", "users")
WHOLE = ("products", "pipelines", "stages", "users")
TOKEN = "cassette-access-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
DOCS = "https://developers.pipedrive.com/docs/api/v1/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
COMPANY = "https://northwind-fitness.pipedrive.com"


def config(token: str | None = TOKEN, api_domain: str | None = COMPANY) -> ResolvedConfig:
    credentials = {"access_token": token} if token is not None else {}
    if api_domain is not None:
        credentials["api_domain"] = api_domain
    return ResolvedConfig(settings={}, auth_type="oauth2", credentials=credentials)


def keyed(domain: Any = "northwind-fitness", token: str = "api-token-1") -> ResolvedConfig:  # noqa: S107
    settings = {"company_domain": domain} if domain is not None else {}
    return ResolvedConfig(settings=settings, auth_type="api_key", credentials={"api_token": token})


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         full_refresh: bool = False) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = Pipedrive(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s, full_refresh=full_refresh) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def rows(stream: str) -> list[dict[str, Any]]:
    doc = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    return [r for i in doc["interactions"] for r in i["response"]["json"]["data"]]


def listed(**extra: str) -> dict[str, str]:
    return {"limit": LIMIT, "sort_by": "update_time", "sort_direction": "asc", **extra}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_eight_streams_and_two_ways_to_sign_in() -> None:
    spec = Pipedrive().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert [s["name"] for s in spec["streams"] if s["cursor_field"] is None] == list(WHOLE)
    assert {s["cursor_field"] for s in spec["streams"] if s["cursor_field"]} == {"update_time"}
    assert [a["type"] for a in spec["auth"]] == ["oauth2", "api_key"]
    assert spec["auth"][0] == {"type": "oauth2", "provider": "pipedrive"}
    assert list(spec["config_schema"]["properties"]) == ["company_domain"]
    assert set(INCREMENTAL) == set(STREAMS) - set(WHOLE)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "pipedrive"]
    assert found.load() is Pipedrive


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_reference_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "pipedrive" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(DOCS)
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == BEARER for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_companys_own_address() -> None:
    spec = Pipedrive().spec()
    assert Pipedrive.base_for(spec, config()) == COMPANY
    assert Pipedrive.base_for(spec, keyed()) == COMPANY
    sim = dataclasses.replace(keyed(), base_url="http://sim/api/pipedrive")
    assert Pipedrive.base_for(spec, sim) == "http://sim/api/pipedrive"
    assert Pipedrive().settings_errors(keyed()) == []
    assert Pipedrive().settings_errors(config(api_domain="https://evil.test")) == [
        "/credentials/api_domain: the sign-in's address"
    ]
    for wrong in (None, "evil.test/x", "Northwind", "-x"):
        errors = Pipedrive().settings_errors(keyed(wrong))
        assert errors in (["/settings: the address"], ["/settings/company_domain: pattern"]), (wrong, errors)


def test_an_api_token_goes_in_its_own_header_never_shown() -> None:
    import requests

    prepared = requests.Request("GET", COMPANY + "/api/v1/users/me").prepare()
    auth = Pipedrive().auth(keyed(token="secret-token-9"))
    assert auth(prepared).headers["x-api-token"] == "secret-token-9"
    assert "secret-token-9" not in repr(auth) and repr(auth) == "_Token(x-api-token, ...)"
    bearer = Pipedrive().auth(config())
    assert bearer(requests.Request("GET", COMPANY).prepare()).headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in repr(bearer)


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_last_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    found = rows(stream)
    assert [r["id"] for r in out.records[stream]] == [r["id"] for r in found]
    assert [p.sequence for p in out.pages[stream]] == ([1] if stream == "users" else [1, 2])
    state = out.states[stream]
    if stream in WHOLE:
        assert state == StreamState()
    else:
        newest = max(r["update_time"] for r in found)
        assert state.cursor == newest
        assert state.boundary == frozenset(
            {record_key(r, ["id"]) for r in found if r["update_time"] == newest}
        )


def test_a_first_sync_lists_everything_oldest_change_first() -> None:
    session, replay = replay_session(load(CASSETTES / "deals.json"))
    collect(Pipedrive(session, clock=lambda: NOW).read(config(), [StreamSelection("deals")], {}))
    assert [q for _, _, q in replay.calls] == [listed(), listed(cursor="eyJdealsIjoyfQ")]


def test_the_next_sync_lists_what_changed_since_the_cursor() -> None:
    newest = {"id": 103, "title": "x", "update_time": "2026-02-13T08:30:00Z"}
    later = {"id": 104, "title": "y", "update_time": "2026-03-01T10:00:00Z"}
    answer = {"success": True, "data": [newest, later], "additional_data": {"next_cursor": None}}
    tape = cassette("pipedrive", interaction("/api/v2/deals", listed(updated_since="2026-02-13T08:30:00Z"),
                                             json=answer), reference=DOCS)  # fmt: skip
    before = StreamState("2026-02-13T08:30:00Z", frozenset({record_key(newest, ["id"])}))
    out, unplayed = read(tape, streams=("deals",), state={"deals": before})
    assert unplayed == [] and [r["id"] for r in out.records["deals"]] == [104]
    assert out.states["deals"].cursor == "2026-03-01T10:00:00Z"


def test_lists_stay_in_their_records_for_bronze_to_make_child_tables() -> None:
    out, _ = read(load(CASSETTES / "persons.json"), streams=("persons",))
    ravi = next(r for r in out.records["persons"] if r["id"] == 502)
    assert [e["value"] for e in ravi["emails"]] == ["ravi.kumar@example.com", "ravi@kumartraders.example.com"]
    deals, _ = read(load(CASSETTES / "deals.json"), streams=("deals",))
    assert str(next(r for r in deals.records["deals"] if r["id"] == 102)["value"]) == "125000.5"


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


def test_an_api_token_reads_the_companys_address_with_its_header() -> None:
    tape = cassette(
        "pipedrive",
        interaction("/api/v1/users", request_headers={"x-api-token": "api-token-1"},
                    json={"success": True, "data": []}),
        reference=DOCS,
    )  # fmt: skip
    session, replay = replay_session(tape)
    out = collect(Pipedrive(session, clock=lambda: NOW).read(keyed(), [StreamSelection("users")], {}))
    assert replay.unplayed() == [] and out.records.get("users", []) == []


def test_an_expired_token_during_a_read_ends_the_stream_as_unauthorized() -> None:
    error = {"success": False, "error": "unauthorized access", "errorCode": 401}
    tape = cassette(
        "pipedrive", interaction("/api/v2/deals", listed(), status=401, json=error), reference=DOCS
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("deals",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == ("unauthorized", "deals", 401)
    assert "access" not in str(caught.value)


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_signed_in_user() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Pipedrive(session).check(config()).ok
    assert replay.unplayed() == []


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthorized"), (403, "forbidden"), (429, "rate_limited")]
)
def test_a_check_says_why_it_failed(status: int, reason: str) -> None:
    tape = cassette("pipedrive", interaction("/api/v1/users/me", status=status,
                                             json={"success": False, "error": "words Pipedrive wrote"}),
                    reference=DOCS)  # fmt: skip
    session, _ = replay_session(tape, attempts=1)
    result = Pipedrive(session).check(config())
    assert (result.ok, result.reason) == (False, reason)


def test_a_check_without_a_token_or_an_address_asks_nothing() -> None:
    for cfg in (config(None), config(api_domain=None), keyed(None)):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert Pipedrive(session).check(cfg).reason == "invalid_settings"
        assert replay.calls == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Pipedrive, config(), CASSETTES, now=NOW) == []
