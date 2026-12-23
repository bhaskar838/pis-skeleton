"""The QuickBooks Online connector against its synthetic cassettes (P4-T7e, ADR-0133), on dlt's retrying session."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_quickbooks_online import ENTITIES, QueryPages, QuickBooksOnline, statement
from dcs_connector_quickbooks_online.connector import PAGE
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = tuple(ENTITIES)
TOKEN = "cassette-access-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}
REALM = "4620816365175201"
BASE = f"/v3/company/{REALM}"
NOW = datetime(2026, 3, 10, tzinfo=UTC)


def config(token: str | None = TOKEN, realm: str | None = REALM) -> ResolvedConfig:
    credentials = {"access_token": token} if token is not None else {}
    if realm is not None:
        credentials["realmId"] = realm
    return ResolvedConfig(settings={}, auth_type="oauth2", credentials=credentials)


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         full_refresh: bool = False) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = QuickBooksOnline(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s, full_refresh=full_refresh) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def rows(stream: str) -> list[dict[str, Any]]:
    doc = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    return [
        r
        for i in doc["interactions"]
        for r in i["response"]["json"].get("QueryResponse", {}).get(ENTITIES[stream], [])
    ]


def paged(text: str, position: int) -> dict[str, str]:
    return {"query": f"{text} STARTPOSITION {position} MAXRESULTS {PAGE}"}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_eight_streams_read_by_their_last_change() -> None:
    spec = QuickBooksOnline().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert {s["cursor_field"] for s in spec["streams"]} == {"MetaData.LastUpdatedTime"}
    assert spec["auth"] == [{"type": "oauth2", "provider": "intuit"}]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "quickbooks_online"]
    assert found.load() is QuickBooksOnline


def test_the_sign_in_asks_for_the_books_and_keeps_the_company_the_callback_names() -> None:
    intuit = load_providers()["intuit"]
    assert intuit.base_scopes == ("com.intuit.quickbooks.accounting",) and intuit.client_auth == "basic"
    assert set(intuit.from_callback) == {"realmId"} and intuit.keep["realmId"].fits(REALM)
    assert not intuit.keep["realmId"].fits("123/../456")


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_source_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "quickbooks_online" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(
        ("https://github.com/intuit/", "https://github.com/IntuitDeveloper/")
    )
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == HEADERS for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_company_the_sign_in_named() -> None:
    spec = QuickBooksOnline().spec()
    assert QuickBooksOnline.base_for(spec, config()) == f"https://quickbooks.api.intuit.com{BASE}"
    sim = dataclasses.replace(config(), base_url="http://sim/api/quickbooks_online/")
    assert QuickBooksOnline.base_for(spec, sim) == f"http://sim/api/quickbooks_online{BASE}"
    for wrong in (None, "12/../34", "abc", "1" * 40):
        assert QuickBooksOnline().settings_errors(config(realm=wrong)) == ["/settings: the address"]


# --------------------------------------------------------------------------------------------------- reading
def test_the_statement_is_the_sdks_query_from_the_cursor_to_the_second() -> None:
    assert statement("Invoice", None) == "select * from Invoice orderby MetaData.LastUpdatedTime"
    assert statement("Invoice", "2026-01-05T18:15:00.250000Z") == (
        "select * from Invoice where MetaData.LastUpdatedTime >= '2026-01-05T18:15:00+00:00' "
        "orderby MetaData.LastUpdatedTime"
    )
    assert "+05:30" in statement("Bill", "2026-01-05T18:15:00+05:30")


@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_empty_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    found = rows(stream)
    assert [r["Id"] for r in out.records[stream]] == [r["Id"] for r in found]
    newest = max(found, key=lambda r: datetime.fromisoformat(r["MetaData"]["LastUpdatedTime"]))
    assert out.states[stream].cursor == newest["MetaData"]["LastUpdatedTime"]


def test_pages_go_on_after_the_records_each_gave_until_one_gives_none() -> None:
    session, replay = replay_session(load(CASSETTES / "invoices.json"))
    collect(QuickBooksOnline(session, clock=lambda: NOW).read(config(), [StreamSelection("invoices")], {}))
    text = statement("Invoice", None)
    assert [q for _, _, q in replay.calls] == [paged(text, 1), paged(text, 3), paged(text, 4)]


def test_the_next_sync_queries_from_the_cursor_and_drops_the_boundary_it_read() -> None:
    newest = {"Id": "131", "MetaData": {"LastUpdatedTime": "2026-01-15T10:15:00-08:00"}}
    later = {"Id": "140", "MetaData": {"LastUpdatedTime": "2026-03-01T09:00:00-08:00"}}
    text = statement("Invoice", "2026-01-15T18:15:00Z")
    tape = cassette(
        "quickbooks_online",
        interaction(f"{BASE}/query", paged(text, 1), json={"QueryResponse": {"Invoice": [newest, later]}}),
        interaction(f"{BASE}/query", paged(text, 3), json={"QueryResponse": {}}),
        reference="https://github.com/intuit/QuickBooks-V3-Java-SDK",
    )
    before = StreamState("2026-01-15T10:15:00-08:00", frozenset({record_key(newest, ["Id"])}))
    out, unplayed = read(tape, streams=("invoices",), state={"invoices": before})
    assert unplayed == [] and [r["Id"] for r in out.records["invoices"]] == ["140"]
    assert out.states["invoices"].cursor == "2026-03-01T09:00:00-08:00"


def test_lines_stay_lists_and_amounts_keep_what_intuit_wrote() -> None:
    out, _ = read(load(CASSETTES / "invoices.json"), streams=("invoices",))
    first = out.records["invoices"][0]
    assert first["Line"][0]["Description"] == "Annual service plan" and str(first["TotalAmt"]) == "1200.5"
    assert first["CustomerRef"] == {"value": "58", "name": "Amy's Fitness Studio"}


def test_an_answer_without_query_response_is_a_changed_api() -> None:
    text = statement("Item", None)
    tape = cassette("quickbooks_online", interaction(f"{BASE}/query", paged(text, 1), json={"time": "x"}),
                    reference="https://github.com/intuit/QuickBooks-V3-Java-SDK")  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("items",))
    assert (caught.value.reason, caught.value.stream) == ("vendor_error", "items")


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


def test_an_expired_token_ends_the_stream_as_unauthorized() -> None:
    fault = {
        "Fault": {
            "Error": [{"Message": "message=AuthenticationFailed", "code": "3200"}],
            "type": "AUTHENTICATION",
        }
    }
    text = statement("Customer", None)
    tape = cassette("quickbooks_online", interaction(f"{BASE}/query", paged(text, 1), status=401, json=fault),
                    reference="https://github.com/intuit/QuickBooks-V3-Java-SDK")  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("customers",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == (
        "unauthorized",
        "customers",
        401,
    )


def test_the_paginator_keeps_the_statement_and_moves_by_the_records_given() -> None:
    import requests

    pages = QueryPages()
    request = requests.Request("GET", "https://x/query", params={"query": "select * from Item"})
    pages.init_request(request)
    assert request.params["query"] == f"select * from Item STARTPOSITION 1 MAXRESULTS {PAGE}"
    pages.update_state(requests.Response(), [1, 2, 3])
    pages.update_request(request)
    assert (
        request.params["query"] == f"select * from Item STARTPOSITION 4 MAXRESULTS {PAGE}"
        and pages.has_next_page
    )
    pages.update_state(requests.Response(), [])
    assert not pages.has_next_page


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_companys_information() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert QuickBooksOnline(session).check(config()).ok
    assert replay.unplayed() == []


def test_a_check_without_a_token_or_a_company_asks_nothing() -> None:
    for cfg in (config(None), config(realm=None)):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert QuickBooksOnline(session).check(cfg).reason == "invalid_settings"
        assert replay.calls == []


def test_the_token_never_shows_in_the_auths_repr() -> None:
    auth = QuickBooksOnline().auth(config())
    assert TOKEN not in repr(auth) and repr(auth) == "_Bearer(...)"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(QuickBooksOnline, config(), CASSETTES, now=NOW) == []
