"""The Zoho CRM connector against its synthetic cassettes (P4-T7c, ADR-0130), replayed on dlt's retrying session."""

from __future__ import annotations

import dataclasses
import json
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
from dcs_connector_zoho_crm import MODULES, PER_PAGE, ZohoCrm, since

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("leads", "contacts", "accounts", "deals", "products", "tasks", "calls", "events", "users")
TOKEN = "cassette-access-token"
HEADER = {"Authorization": f"Zoho-oauthtoken {TOKEN}"}
DOCS = "https://www.zoho.com/crm/developer/docs/api/v8/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
API = "https://www.zohoapis.in"


def config(token: str | None = TOKEN, api_domain: str | None = API) -> ResolvedConfig:
    credentials = {"access_token": token} if token is not None else {}
    if api_domain is not None:
        credentials["api_domain"] = api_domain
    return ResolvedConfig(settings={}, auth_type="oauth2", credentials=credentials)


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         full_refresh: bool = False) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = ZohoCrm(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s, full_refresh=full_refresh) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def rows(stream: str) -> list[dict[str, Any]]:
    doc = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    key = "users" if stream == "users" else "data"
    return [r for i in doc["interactions"] for r in i["response"]["json"][key]]


def query(stream: str, **extra: str) -> dict[str, str]:
    _, fields = MODULES[stream]
    return {
        "fields": ",".join(fields),
        "per_page": PER_PAGE,
        "sort_by": "Modified_Time",
        "sort_order": "asc",
        **extra,
    }


def page(found: list[dict[str, Any]], token: str | None) -> dict[str, Any]:
    return {"data": found, "info": {"per_page": 200, "count": len(found), "more_records": token is not None,
                                     "next_page_token": token}}  # fmt: skip


def deal(rid: str, modified: str) -> dict[str, Any]:
    return {"id": rid, "Deal_Name": f"Deal {rid}", "Modified_Time": modified}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_nine_streams_and_signs_in_with_zoho() -> None:
    spec = ZohoCrm().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert all(s["default"] for s in spec["streams"])
    assert [s["name"] for s in spec["streams"] if s["cursor_field"] is None] == ["users"]
    assert {s["cursor_field"] for s in spec["streams"] if s["cursor_field"]} == {"Modified_Time"}
    assert spec["auth"] == [{"type": "oauth2", "provider": "zoho"}]
    assert spec["config_schema"]["properties"] == {}


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "zoho_crm"]
    assert found.load() is ZohoCrm


def test_every_stream_has_its_scope_in_the_provider_file() -> None:
    provider = load_providers()["zoho"]
    assert set(provider.connector_scopes["zoho_crm"]) == set(STREAMS)
    assert scopes_for(provider, "zoho_crm", ["deals", "users"]) == [
        "ZohoCRM.modules.deals.READ", "ZohoCRM.users.READ",
    ]  # fmt: skip


def test_a_stream_names_fewer_than_fifty_fields_and_never_a_description() -> None:
    for name, (_, fields) in MODULES.items():
        assert "Modified_Time" in fields and len(set(fields)) == len(fields) <= 50, name
        assert not [f for f in fields if any(w in f.lower() for w in ("description", "note", "body"))], name


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_reference_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "zoho_crm" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(DOCS)
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == HEADER for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_accounts_data_centre() -> None:
    spec = ZohoCrm().spec()
    assert ZohoCrm.base_for(spec, config()) == API
    assert ZohoCrm.base_for(spec, dataclasses.replace(config(), base_url="http://sim/api/zoho_crm")) == (
        "http://sim/api/zoho_crm"
    )
    for wrong in (None, "https://www.zohoapis.evil.test", "http://www.zohoapis.com"):
        assert ZohoCrm().settings_errors(config(api_domain=wrong)) == [
            "/credentials/api_domain: the sign-in's address"
        ]


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_last_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    found = rows(stream)
    assert [r["id"] for r in out.records[stream]] == [r["id"] for r in found]
    assert [p.sequence for p in out.pages[stream]] == [1, 2]
    state = out.states[stream]
    if stream == "users":
        assert state == StreamState()
    else:
        newest = max(found, key=lambda r: datetime.fromisoformat(r["Modified_Time"]))["Modified_Time"]
        assert state.cursor == newest
        assert state.boundary == frozenset(
            {record_key(r, ["id"]) for r in found if r["Modified_Time"] == newest}
        )


def test_a_first_sync_asks_for_everything_oldest_change_first_without_if_modified_since() -> None:
    session, replay = replay_session(load(CASSETTES / "deals.json"))
    collect(ZohoCrm(session, clock=lambda: NOW).read(config(), [StreamSelection("deals")], {}))
    assert [q for _, _, q in replay.calls] == [query("deals"), query("deals", page_token="deals-2a7f9c")]
    assert since(None, "x") == {}


def test_values_keep_what_zoho_wrote_and_lookups_are_objects() -> None:
    out, _ = read(load(CASSETTES / "deals.json"), streams=("deals",))
    by_id = {r["id"]: r for r in out.records["deals"]}
    assert str(by_id["4876876000000700002"]["Amount"]) == "125000.5"
    assert by_id["4876876000000700001"]["Account_Name"] == {"name": "Lotus Wellness Pvt Ltd",
                                                            "id": "4876876000000600002"}  # fmt: skip
    assert by_id["4876876000000700003"]["Amount"] is None


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


def test_the_next_sync_asks_since_the_cursor_and_drops_the_boundary_it_read() -> None:
    newest = deal("d4", "2026-02-13T14:20:00+05:30")
    later = deal("d5", "2026-03-01T09:00:00+05:30")
    asked = {"If-Modified-Since": "2026-02-13T08:50:00+00:00", **HEADER}
    tape = cassette("zoho_crm", interaction("/crm/v8/Deals", query("deals"), request_headers=asked,
                                            json=page([newest, later], None)), reference=DOCS)  # fmt: skip
    before = StreamState("2026-02-13T14:20:00+05:30", frozenset({record_key(newest, ["id"])}))
    out, unplayed = read(tape, streams=("deals",), state={"deals": before})
    assert unplayed == []
    assert [r["id"] for r in out.records["deals"]] == ["d5"]
    assert out.states["deals"].cursor == "2026-03-01T09:00:00+05:30"


@pytest.mark.parametrize("status", [204, 304])
def test_nothing_changed_since_the_cursor_ends_the_stream_and_keeps_it(status: int) -> None:
    asked = {"If-Modified-Since": "2026-02-13T08:50:00+00:00"}
    tape = cassette("zoho_crm", interaction("/crm/v8/Deals", query("deals"), request_headers=asked, status=status,
                                            body=""), reference=DOCS)  # fmt: skip
    before = StreamState("2026-02-13T14:20:00+05:30", frozenset({"k"}))
    out, unplayed = read(tape, streams=("deals",), state={"deals": before})
    assert unplayed == [] and out.records.get("deals", []) == []
    assert out.states["deals"] == before


def test_a_full_refresh_asks_for_everything_again() -> None:
    before = StreamState("2026-02-13T14:20:00+05:30", frozenset())
    out, unplayed = read(load(CASSETTES / "deals.json"), streams=("deals",), state={"deals": before},
                         full_refresh=True)  # fmt: skip
    assert unplayed == [] and len(out.records["deals"]) == len(rows("deals"))


def test_users_are_read_whole_page_by_page_whatever_the_state() -> None:
    old = {"users": StreamState("2026-01-01T00:00:00+05:30", frozenset())}
    session, replay = replay_session(load(CASSETTES / "users.json"))
    out = collect(ZohoCrm(session, clock=lambda: NOW).read(config(), [StreamSelection("users")], old))
    assert replay.unplayed() == []
    assert [q for _, _, q in replay.calls] == [
        {"type": "AllUsers", "per_page": "200", "page": "1"},
        {"type": "AllUsers", "per_page": "200", "page": "2"},
    ]
    assert [r["status"] for r in out.records["users"]] == ["active", "active", "disabled"]


def test_an_expired_token_during_a_read_ends_the_stream_as_unauthorized() -> None:
    error = {"code": "INVALID_TOKEN", "details": {}, "message": "invalid oauth token", "status": "error"}
    tape = cassette("zoho_crm", interaction("/crm/v8/Leads", query("leads"), status=401, json=error),
                    reference=DOCS)  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("leads",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == ("unauthorized", "leads", 401)
    assert "oauth" not in str(caught.value)


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_signed_in_user_with_zohos_header() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert ZohoCrm(session).check(config()).ok
    assert replay.unplayed() == []


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthorized"), (403, "forbidden"), (429, "rate_limited")]
)
def test_a_check_says_why_it_failed(status: int, reason: str) -> None:
    error = {"code": "SOMETHING", "details": {}, "message": "words Zoho wrote", "status": "error"}
    tape = cassette("zoho_crm", interaction("/crm/v8/users", {"type": "CurrentUser"}, status=status, json=error),
                    reference=DOCS)  # fmt: skip
    session, _ = replay_session(tape, attempts=1)
    result = ZohoCrm(session).check(config())
    assert (result.ok, result.reason) == (False, reason)


def test_a_check_without_a_token_or_an_address_asks_nothing() -> None:
    for cfg in (config(None), config(api_domain=None)):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert ZohoCrm(session).check(cfg).reason == "invalid_settings"
        assert replay.calls == []


def test_the_token_never_shows_in_the_auths_repr() -> None:
    auth = ZohoCrm().auth(config())
    assert TOKEN not in repr(auth) and repr(auth) == "_ZohoToken(...)"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(ZohoCrm, config(), CASSETTES, now=NOW) == []
