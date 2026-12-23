"""The Zoho Books connector against its synthetic cassettes (P4-T7f, ADR-0134), replayed on dlt's retrying session."""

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
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_zoho_books import LISTS, ZohoBooks

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = tuple(LISTS)
TOKEN = "cassette-access-token"
HEADER = {"Authorization": f"Zoho-oauthtoken {TOKEN}"}
DOCS = "https://www.zoho.com/books/api/v3/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
API = "https://www.zohoapis.in"
ORG = "60012345678"


def config(organization: str | None = None, api_domain: str | None = API) -> ResolvedConfig:
    credentials = {"access_token": TOKEN} | ({"api_domain": api_domain} if api_domain else {})
    return ResolvedConfig(
        settings={"organization_id": organization} if organization else {},
        auth_type="oauth2",
        credentials=credentials,
    )


def read(
    *cassettes: Cassette, streams: tuple[str, ...], cfg: ResolvedConfig | None = None
) -> tuple[Collected, list[int]]:
    session, replay = replay_session(*cassettes)
    events = ZohoBooks(session, clock=lambda: NOW).read(
        cfg or config(), [StreamSelection(s) for s in streams], {}
    )
    return collect(events), replay.unplayed()


def org(oid: str, default: Any = False) -> dict[str, Any]:
    return {"organization_id": oid, "name": f"Org {oid}", "is_default_org": default}


def organizations(*found: dict[str, Any]) -> dict[str, Any]:
    return interaction(
        "/books/v3/organizations", request_headers=HEADER, json={"code": 0, "organizations": list(found)}
    )


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_seven_streams_read_whole_and_signs_in_with_zoho() -> None:
    spec = ZohoBooks().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert all(s["cursor_field"] is None for s in spec["streams"])
    assert spec["auth"] == [{"type": "oauth2", "provider": "zoho"}]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "zoho_books"]
    assert found.load() is ZohoBooks


def test_every_stream_asks_for_its_scope_and_the_organisations() -> None:
    zoho = load_providers()["zoho"]
    assert set(zoho.connector_scopes["zoho_books"]) == set(STREAMS)
    assert scopes_for(zoho, "zoho_books", ["invoices", "items"]) == [
        "ZohoBooks.invoices.READ",
        "ZohoBooks.settings.READ",
    ]
    assert not [s for s in scopes_for(zoho, "zoho_books", STREAMS) if s.startswith("ZohoCRM")]


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_reference_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "zoho_books" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(DOCS)
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == HEADER for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_the_default_organisation_page_by_page(stream: str) -> None:
    session, replay = replay_session(load(CASSETTES / f"{stream}.json"))
    out = collect(ZohoBooks(session, clock=lambda: NOW).read(config(), [StreamSelection(stream)], {}))
    assert replay.unplayed() == [] and len(out.records[stream]) == 3
    assert out.states[stream] == StreamState()
    asked = [q for _, p, q in replay.calls if p != "/books/v3/organizations"]
    assert asked == [{"per_page": "200", "organization_id": ORG, "page": str(n)} for n in (1, 2)]


def test_values_keep_what_zoho_wrote() -> None:
    out, _ = read(load(CASSETTES / "invoices.json"), streams=("invoices",))
    assert [str(r["balance"]) for r in out.records["invoices"]] == ["59000", "18000.5", "450"]


@pytest.mark.parametrize(
    ("found", "named", "reason"),
    [
        ([], None, "not_found"),
        ([org("1"), org("2")], None, "invalid_settings"),  # several and no default: the owner names one
        ([org("1", True)], "2", "not_found"),
        ([org("x1", True)], None, "vendor_error"),
    ],
)
def test_the_organisation_must_be_one_the_sign_in_reaches(
    found: list[dict[str, Any]], named: str | None, reason: str
) -> None:
    tape = cassette("zoho_books", organizations(*found), reference=DOCS)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("items",), cfg=config(named))
    assert (caught.value.reason, caught.value.stream) == (reason, "items")


def test_the_owner_names_another_organisation() -> None:
    tape = cassette(
        "zoho_books",
        organizations(org(ORG, True), org("777")),
        interaction("/books/v3/items", {"per_page": "200", "organization_id": "777", "page": "1"},
                    request_headers=HEADER,
                    json={"code": 0, "items": [], "page_context": {"page": 1, "has_more_page": False}}),
        reference=DOCS,
    )  # fmt: skip
    out, unplayed = read(tape, streams=("items",), cfg=config("777"))
    assert unplayed == [] and out.records.get("items", []) == []


def test_organisations_not_where_the_api_documents_them_fail_the_stream() -> None:
    tape = cassette("zoho_books", interaction("/books/v3/organizations", json={"code": 0}), reference=DOCS)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("items",))
    assert caught.value.reason == "vendor_error"


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_lists_the_organisations_at_the_accounts_data_centre() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert ZohoBooks(session).check(config()).ok
    assert replay.unplayed() == []
    assert ZohoBooks.base_for(ZohoBooks().spec(), config()) == API
    sim = dataclasses.replace(config(), base_url="http://sim/api/zoho_books")
    assert ZohoBooks.base_for(ZohoBooks().spec(), sim) == "http://sim/api/zoho_books"


def test_a_check_without_the_accounts_address_asks_nothing_and_the_token_never_shows() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert (
        ZohoBooks(session).check(config(api_domain=None)).reason == "invalid_settings" and replay.calls == []
    )
    auth = ZohoBooks().auth(config())
    assert TOKEN not in repr(auth) and repr(auth) == "_ZohoToken(...)"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(ZohoBooks, config(), CASSETTES, now=NOW) == []
