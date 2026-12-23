"""The Xero connector against its synthetic cassettes (P4-T7e, ADR-0133), replayed on dlt's retrying session."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers, scopes_for
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_xero import Xero, iso_dates

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("invoices", "bills", "credit_notes", "payments", "contacts", "accounts", "users")
TOKEN = "cassette-access-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
TENANT = "b1e3a8f2-5c4d-4e6f-8a9b-0c1d2e3f4a5b"
REF = "https://github.com/XeroAPI/Xero-OpenAPI"
NOW = datetime(2026, 3, 10, tzinfo=UTC)


def config(token: str | None = TOKEN, organisation: str | None = None) -> ResolvedConfig:
    return ResolvedConfig(
        settings={"organisation": organisation} if organisation else {},
        auth_type="oauth2",
        credentials={"access_token": token} if token is not None else {},
    )


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         cfg: ResolvedConfig | None = None) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = Xero(session, clock=lambda: NOW).read(
        cfg or config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def connection(tenant: str, name: str, kind: str = "ORGANISATION") -> dict[str, Any]:
    return {
        "id": "9a8b7c6d-0001-4e5f-8a9b-1c2d3e4f5a61",
        "tenantId": tenant,
        "tenantType": kind,
        "tenantName": name,
    }


def connections(*found: dict[str, Any]) -> dict[str, Any]:
    return interaction("/Connections", request_headers=BEARER, json=list(found))


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_seven_streams_read_by_their_last_change() -> None:
    spec = Xero().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert {s["cursor_field"] for s in spec["streams"]} == {"UpdatedDateUTC"}
    assert spec["auth"] == [{"type": "oauth2", "provider": "xero"}]
    assert list(spec["config_schema"]["properties"]) == ["organisation"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "xero"]
    assert found.load() is Xero


def test_every_stream_has_its_scope_and_a_refresh_token_is_asked_for() -> None:
    provider = load_providers()["xero"]
    assert set(provider.connector_scopes["xero"]) == set(STREAMS)
    assert scopes_for(provider, "xero", ["invoices", "contacts"]) == [
        "accounting.contacts.read", "accounting.transactions.read", "offline_access",
    ]  # fmt: skip


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_source_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "xero" and tape.synthetic and tape.reference == REF
    assert scrub_errors(tape) == []
    assert all(dict(i.headers).items() >= BEARER.items() for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# ------------------------------------------------------------------------------------------------- the dates
def test_microsoft_json_dates_become_instants_at_any_depth() -> None:
    raw = {
        "Date": "/Date(1518652800000+0000)/",
        "Nested": [{"At": "/Date(1573755038314)/"}],
        "Text": "/Date(x)/",
        "N": 7,
    }
    assert iso_dates(raw) == {
        "Date": "2018-02-15T00:00:00Z",
        "Nested": [{"At": "2019-11-14T18:10:38.314000Z"}],
        "Text": "/Date(x)/",
        "N": 7,
    }


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_for_the_connected_organisation(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == [] and len(out.records[stream]) == 3
    assert all(not str(v).startswith("/Date(") for r in out.records[stream] for v in r.values())
    newest = max(r["UpdatedDateUTC"] for r in out.records[stream])
    assert out.states[stream].cursor == newest
    assert b"/Date(" in out.pages[stream][0].body  # landing keeps what Xero sent


def test_invoices_and_bills_are_one_resource_told_apart_by_type() -> None:
    session, replay = replay_session(load(CASSETTES / "invoices.json"), load(CASSETTES / "bills.json"))
    collect(
        Xero(session, clock=lambda: NOW).read(
            config(), [StreamSelection("invoices"), StreamSelection("bills")], {}
        )
    )
    wheres = [q.get("where") for _, p, q in replay.calls if p.endswith("/Invoices")]
    assert wheres == ['Type=="ACCREC"'] * 3 + ['Type=="ACCPAY"'] * 3


def test_the_next_sync_asks_since_the_cursor_for_the_organisation() -> None:
    newest = {"ContactID": "c1", "Name": "A", "UpdatedDateUTC": "/Date(1768537800000+0000)/"}
    later = {"ContactID": "c2", "Name": "B", "UpdatedDateUTC": "/Date(1772366400000+0000)/"}
    since = {"xero-tenant-id": TENANT, "If-Modified-Since": "2026-01-16T04:30:00Z"}
    tape = cassette(
        "xero",
        connections(connection(TENANT, "Northwind Fitness NZ")),
        interaction(
            "/api.xro/2.0/Contacts", {"page": "1"}, request_headers=since, json={"Contacts": [newest, later]}
        ),
        interaction("/api.xro/2.0/Contacts", {"page": "2"}, request_headers=since, json={"Contacts": []}),
        reference=REF,
    )
    before = StreamState("2026-01-16T04:30:00Z", frozenset({record_key({"ContactID": "c1"}, ["ContactID"])}))
    out, unplayed = read(tape, streams=("contacts",), state={"contacts": before})
    assert unplayed == [] and [r["ContactID"] for r in out.records["contacts"]] == ["c2"]
    assert out.states["contacts"].cursor == "2026-03-01T12:00:00Z"


@pytest.mark.parametrize(
    ("found", "organisation", "reason"),
    [
        ([], None, "not_found"),
        ([connection("11111111-1111-1111-1111-111111111111", "A Practice", "PRACTICE")], None, "not_found"),
        (
            [connection(TENANT, "One"), connection("22222222-2222-2222-2222-222222222222", "Two")],
            None,
            "invalid_settings",
        ),
        ([connection(TENANT, "One")], "Another", "not_found"),
        ([connection("not-a-uuid", "One")], None, "vendor_error"),
    ],
)
def test_the_organisation_must_be_one_the_sign_in_connected(
    found: list[dict[str, Any]], organisation: str | None, reason: str
) -> None:
    tape = cassette("xero", connections(*found), reference=REF)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("accounts",), cfg=config(organisation=organisation))
    assert (caught.value.reason, caught.value.stream) == (reason, "accounts")


def test_the_owner_names_one_of_several_organisations() -> None:
    other = "22222222-2222-2222-2222-222222222222"
    tape = cassette(
        "xero",
        connections(connection(TENANT, "One"), connection(other, "Northwind Two")),
        interaction("/api.xro/2.0/Users", request_headers={"xero-tenant-id": other}, json={"Users": []}),
        reference=REF,
    )
    out, unplayed = read(tape, streams=("users",), cfg=config(organisation=" northwind two "))
    assert unplayed == [] and out.records.get("users", []) == []


def test_connections_not_as_documented_fail_the_stream() -> None:
    tape = cassette("xero", interaction("/Connections", json={"tenants": []}), reference=REF)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("users",))
    assert caught.value.reason == "vendor_error"


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_lists_the_connections() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Xero(session).check(config()).ok
    assert replay.unplayed() == []


def test_a_check_without_a_token_asks_nothing_and_the_token_never_shows() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Xero(session).check(config(None)).reason == "invalid_settings" and replay.calls == []
    auth = Xero().auth(config())
    assert TOKEN not in repr(auth) and repr(auth) == "_Bearer(...)"
    sim = dataclasses.replace(config(), base_url="http://sim/api/xero")
    assert Xero.base_for(Xero().spec(), sim) == "http://sim/api/xero"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Xero, config(), CASSETTES, now=NOW) == []
