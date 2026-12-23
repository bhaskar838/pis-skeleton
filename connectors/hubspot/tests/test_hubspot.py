"""The HubSpot connector against its synthetic cassettes (P4-T7b, ADR-0124), replayed on dlt's retrying session."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_hubspot import SEARCH_LIMIT, SEARCH_PAGES, SEARCHED, HubSpot
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, canonical_json, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers, scopes_for
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = (
    "contacts", "companies", "deals", "pipelines", "owners", "products", "line_items", "tickets",
    "calls", "emails", "meetings", "notes", "tasks",
)  # fmt: skip
WHOLE = ("pipelines", "owners")  # read whole on every sync
TOKEN = "cassette-access-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
DOCS = "https://developers.hubspot.com/docs/api-reference/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)


def config(token: str | None = TOKEN) -> ResolvedConfig:
    return ResolvedConfig(
        settings={}, auth_type="oauth2", credentials={"access_token": token} if token is not None else {}
    )


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         full_refresh: bool = False) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = HubSpot(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s, full_refresh=full_refresh) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def tape_of(stream: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    return doc


def results(stream: str) -> list[dict[str, Any]]:
    return [r for i in tape_of(stream)["interactions"] for r in i["response"]["json"]["results"]]


def body(stream: str, start: str | None = None, after: str | None = None) -> dict[str, Any]:
    """The search body HubSpot's reference shows, as the stream should send it."""
    _, modified, properties = SEARCHED[stream]
    doc: dict[str, Any] = {
        "sorts": [{"propertyName": modified, "direction": "ASCENDING"}],
        "properties": list(properties),
        "limit": SEARCH_LIMIT,
    }
    if start is not None:
        doc["filterGroups"] = [{"filters": [{"propertyName": modified, "operator": "GTE", "value": start}]}]
    if after is not None:
        doc["after"] = after
    return doc


def search(
    stream: str, request: dict[str, Any], found: list[dict[str, Any]], after: str | None
) -> dict[str, Any]:
    page: dict[str, Any] = {"total": len(found), "results": found}
    if after is not None:
        page["paging"] = {"next": {"after": after}}
    return interaction(
        f"/crm/v3/objects/{SEARCHED[stream][0]}/search",
        method="POST",
        request_json=request,
        request_headers=BEARER,
        json=page,
    )


def deal(rid: str, updated: str) -> dict[str, Any]:
    return {"id": rid, "properties": {"dealname": f"Deal {rid}", "hs_lastmodifieddate": updated},
            "createdAt": updated, "updatedAt": updated, "archived": False}  # fmt: skip


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_thirteen_streams_and_signs_in_with_hubspot() -> None:
    spec = HubSpot().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert [s["name"] for s in spec["streams"] if not s["default"]] == ["products", "line_items"]
    assert [s["name"] for s in spec["streams"] if s["cursor_field"] is None] == list(WHOLE)
    assert {s["cursor_field"] for s in spec["streams"] if s["cursor_field"] is not None} == {"updatedAt"}
    assert spec["auth"] == [{"type": "oauth2", "provider": "hubspot"}]
    assert spec["config_schema"]["properties"] == {}  # nothing to set: a CRM's whole history is read
    assert spec["rate_limit"] == {"strategy": "fixed", "default_rps": 4, "scope": "credential"}


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "hubspot"]
    assert found.load() is HubSpot


def test_every_stream_has_its_scopes_in_the_provider_file() -> None:
    provider = load_providers()["hubspot"]
    assert set(provider.connector_scopes["hubspot"]) == set(STREAMS)
    assert scopes_for(provider, "hubspot", STREAMS) == [
        "crm.objects.companies.read", "crm.objects.contacts.read", "crm.objects.deals.read",
        "crm.objects.owners.read", "e-commerce", "oauth", "tickets",
    ]  # fmt: skip


def test_a_search_names_only_the_properties_a_template_reads_and_never_a_message() -> None:
    for name, (_, modified, properties) in SEARCHED.items():
        assert modified in properties and len(set(properties)) == len(properties), name
        assert not [p for p in properties if any(w in p for w in ("body", "text", "html", "recording"))], name
    assert set(SEARCHED) == set(STREAMS) - set(WHOLE)


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_reference_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "hubspot" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(DOCS)
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == BEARER for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_last_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    found = results(stream)
    assert [r["id"] for r in out.records[stream]] == [r["id"] for r in found]
    assert [p.sequence for p in out.pages[stream]] == ([1] if stream == "pipelines" else [1, 2])
    state = out.states[stream]
    if stream in WHOLE:
        assert state == StreamState()
    else:
        newest = max(r["updatedAt"] for r in found)
        assert state.cursor == newest
        assert state.boundary == frozenset(record_key(r, ["id"]) for r in found if r["updatedAt"] == newest)


@pytest.mark.parametrize("stream", sorted(SEARCHED))
def test_a_first_sync_searches_everything_oldest_change_first(stream: str) -> None:
    session, replay = replay_session(load(CASSETTES / f"{stream}.json"))
    collect(HubSpot(session, clock=lambda: NOW).read(config(), [StreamSelection(stream)], {}))
    first = body(stream)
    after = str((len(results(stream)) + 1) // 2)  # the cassettes split each search in two pages
    assert [json.loads(b or "null") for b in replay.bodies] == [first, {**first, "after": after}]
    assert [(m, q) for m, _, q in replay.calls] == [("POST", {}), ("POST", {})]


def test_properties_keep_the_strings_hubspot_wrote() -> None:
    out, _ = read(load(CASSETTES / "deals.json"), streams=("deals",))
    by_id = {r["id"]: r for r in out.records["deals"]}
    assert by_id["3002"]["properties"]["amount"] == "8500.50"
    assert by_id["3003"]["properties"]["deal_currency_code"] is None
    assert by_id["3005"]["properties"]["amount"] is None
    pipelines, _ = read(load(CASSETTES / "pipelines.json"), streams=("pipelines",))
    stages = pipelines.records["pipelines"][0]["stages"]
    assert [s["id"] for s in stages][:2] == ["appointmentscheduled", "qualifiedtobuy"]
    assert stages[0]["metadata"] == {"isClosed": "false", "probability": "0.2"}


def test_every_stream_in_one_read() -> None:
    tapes = [load(CASSETTES / f"{s}.json") for s in STREAMS]
    out, unplayed = read(*tapes, streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


def test_the_next_sync_searches_from_the_cursor_and_drops_the_boundary_it_read() -> None:
    newest = deal("3004", "2026-03-02T15:45:00.000Z")
    later = deal("3006", "2026-03-08T09:00:00.000Z")
    start = str(int(datetime(2026, 3, 2, 15, 45, tzinfo=UTC).timestamp() * 1000))
    tape = cassette("hubspot", search("deals", body("deals", start), [newest, later], None), reference=DOCS)
    before = StreamState("2026-03-02T15:45:00.000Z", frozenset({record_key(newest, ["id"])}))
    out, unplayed = read(tape, streams=("deals",), state={"deals": before})
    assert unplayed == []
    assert [r["id"] for r in out.records["deals"]] == ["3006"]
    assert out.states["deals"].cursor == "2026-03-08T09:00:00.000Z"


def test_a_full_refresh_searches_from_the_beginning_again() -> None:
    before = StreamState("2026-03-02T15:45:00.000Z", frozenset())
    out, unplayed = read(load(CASSETTES / "deals.json"), streams=("deals",), state={"deals": before},
                         full_refresh=True)  # fmt: skip
    assert unplayed == [] and len(out.records["deals"]) == len(results("deals"))


def test_owners_and_pipelines_are_read_whole_whatever_the_state() -> None:
    old = {s: StreamState("2026-01-01T00:00:00.000Z", frozenset()) for s in WHOLE}
    session, replay = replay_session(*(load(CASSETTES / f"{s}.json") for s in WHOLE))
    out = collect(
        HubSpot(session, clock=lambda: NOW).read(config(), [StreamSelection(s) for s in WHOLE], old)
    )
    assert replay.unplayed() == [] and replay.bodies == [None, None, None]
    assert [q for _, _, q in replay.calls] == [
        {},  # the pipelines, then the owners page by page
        {"limit": "100", "archived": "false"},
        {"limit": "100", "archived": "false", "after": "2"},
    ]
    assert [r["id"] for r in out.records["owners"]] == ["81234567", "81234568", "81234569"]


def test_a_search_stops_at_hubspots_page_cap_and_the_next_sync_goes_on_from_its_cursor() -> None:
    def stamp(i: int) -> str:
        return f"2026-02-{1 + i // 24:02d}T{i % 24:02d}:00:00.000Z"

    pages = [
        search("deals", body("deals", after=str(i) if i else None), [deal(f"d{i}", stamp(i))], str(i + 1))
        for i in range(SEARCH_PAGES)
    ]
    out, unplayed = read(cassette("hubspot", *pages, reference=DOCS), streams=("deals",))
    assert unplayed == []  # the 51st page, which HubSpot refuses, was never asked for
    assert len(out.records["deals"]) == SEARCH_PAGES
    assert [(e.code, e.stream) for e in out.logs] == [("page_cap_reached", "deals")]
    assert out.states["deals"].cursor == stamp(SEARCH_PAGES - 1)


def test_an_expired_token_during_a_read_ends_the_stream_as_unauthorized() -> None:
    error = {
        "status": "error",
        "message": "Authentication credentials not found.",
        "category": "INVALID_AUTHENTICATION",
    }
    tape = cassette(
        "hubspot",
        interaction(
            "/crm/v3/objects/contacts/search",
            method="POST",
            request_json=body("contacts"),
            status=401,
            json=error,
        ),
        reference=DOCS + "overview#error-handling",
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("contacts",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == (
        "unauthorized",
        "contacts",
        401,
    )
    assert "credentials" not in str(caught.value)


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_accounts_details_with_the_bearer_token() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert HubSpot(session).check(config()).ok
    assert replay.unplayed() == []


@pytest.mark.parametrize(
    ("status", "category", "reason"),
    [
        (401, "INVALID_AUTHENTICATION", "unauthorized"),
        (403, "MISSING_SCOPES", "forbidden"),
        (429, "RATE_LIMITS", "rate_limited"),
        (400, "VALIDATION_ERROR", "vendor_error"),
    ],
)
def test_a_check_says_why_it_failed(status: int, category: str, reason: str) -> None:
    error = {"status": "error", "message": "words HubSpot wrote", "category": category}
    tape = cassette("hubspot", interaction("/account-info/v3/details", status=status, json=error),
                    reference=DOCS + "overview#error-handling")  # fmt: skip
    session, _ = replay_session(tape, attempts=1)
    result = HubSpot(session).check(config())
    assert (result.ok, result.reason) == (False, reason)


def test_a_check_without_an_access_token_asks_nothing() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert HubSpot(session).check(config(None)).reason == "invalid_settings"
    assert replay.calls == []


def test_the_token_never_shows_in_the_auths_repr() -> None:
    auth = HubSpot().auth(config())
    assert TOKEN not in repr(auth) and repr(auth) == "_Bearer(...)"


def test_a_search_body_is_canonical_whatever_its_key_order() -> None:
    first = body("tickets")
    assert canonical_json(dict(reversed(list(first.items())))) == canonical_json(first)


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(HubSpot, config(), CASSETTES, now=NOW) == []
