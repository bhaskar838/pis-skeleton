"""The LeadSquared connector against its synthetic cassettes (P4-T7d, ADR-0131), replayed on dlt's retrying session."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_leadsquared import HOSTS, LEAD_FIELDS, LeadSquared, lead_record, lsq_time
from dcs_connector_leadsquared.connector import activity_body, lead_body
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("leads", "activities", "users")
ACCESS, SECRET = "u$cassette-access-key", "cassette-secret-key"
KEYS = {"x-LSQ-AccessKey": ACCESS, "x-LSQ-SecretKey": SECRET}
DOCS = "https://apidocs.leadsquared.com/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
LEADS = "/v2/LeadManagement.svc/Leads.RecentlyModified"
FIRST = lead_body(None, "2026-03-10T00:00:00Z")  # a first sync's body


def config(host: Any = "api-in21.leadsquared.com", secret: str | None = SECRET) -> ResolvedConfig:
    credentials = {"access_key": ACCESS} | ({"secret_key": secret} if secret is not None else {})
    return ResolvedConfig(
        settings={"api_host": host} if host is not None else {},
        auth_type="api_key_pair",
        credentials=credentials,
    )


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None
         ) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = LeadSquared(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def tape_of(stream: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    return doc


def lead(rid: str, modified: str) -> dict[str, Any]:
    return {"LeadPropertyList": [{"Attribute": "ProspectID", "Value": rid},
                                 {"Attribute": "ModifiedOn", "Value": modified}]}  # fmt: skip


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_three_streams_and_a_key_pair() -> None:
    spec = LeadSquared().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert [s["cursor_field"] for s in spec["streams"]] == ["ModifiedOn", "ModifiedOn", None]
    assert [a["type"] for a in spec["auth"]] == ["api_key_pair"]
    assert spec["config_schema"]["properties"]["api_host"]["enum"] == list(HOSTS)


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "leadsquared"]
    assert found.load() is LeadSquared


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_page_and_holds_only_fake_keys(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "leadsquared" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(DOCS)
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == KEYS for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_accounts_region_and_never_elsewhere() -> None:
    spec = LeadSquared().spec()
    assert LeadSquared.base_for(spec, config()) == "https://api-in21.leadsquared.com"
    sim = dataclasses.replace(config(), base_url="http://sim/api/leadsquared")
    assert LeadSquared.base_for(spec, sim) == "http://sim/api/leadsquared"
    for wrong in (None, "evil.test", "api-in21.leadsquared.com.evil.test"):
        with pytest.raises(ConnectorError):
            LeadSquared.base_for(spec, config(wrong))


def test_the_keys_go_in_headers_never_the_query_and_never_shown() -> None:
    import requests

    prepared = LeadSquared().auth(config())(
        requests.Request("GET", "https://api-in21.leadsquared.com/v2").prepare()
    )
    assert {k: prepared.headers[k] for k in KEYS} == KEYS and "?" not in str(prepared.url)
    assert SECRET not in repr(LeadSquared().auth(config()))


# --------------------------------------------------------------------------------------------------- reading
def test_a_range_is_written_as_leadsquared_takes_it() -> None:
    assert lsq_time("2026-01-05T04:30:00Z") == "2026-01-05 04:30:00"
    assert lsq_time("2026-01-05T04:30:00.250000Z") == "2026-01-05 04:30:00"
    assert lsq_time(None) == "2000-01-01 00:00:00"
    body = lead_body("2026-01-05T04:30:00Z", "2026-03-10T00:00:00Z")
    assert body["Parameter"] == {"FromDate": "2026-01-05 04:30:00", "ToDate": "2026-03-10 00:00:00"}
    assert body["Columns"]["Include_CSV"].split(",") == list(LEAD_FIELDS)
    assert (
        body["Sorting"]
        == activity_body(None, "x")["Sorting"]
        == {"ColumnName": "ModifiedOn", "Direction": "0"}
    )


@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_empty_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == [] and len(out.records[stream]) == 3
    if stream == "users":
        assert out.states[stream] == StreamState()
    else:
        newest = max(r["ModifiedOn"] for r in out.records[stream])
        assert out.states[stream].cursor == newest


def test_a_lead_comes_as_one_object_and_its_page_as_received() -> None:
    out, _ = read(load(CASSETTES / "leads.json"), streams=("leads",))
    ravi = out.records["leads"][0]
    assert list(ravi) == list(LEAD_FIELDS) and ravi["FirstName"] == "Ravi" and ravi["Mobile"] is None
    assert b"LeadPropertyList" in out.pages["leads"][0].body  # landing keeps the vendor's shape
    assert [r["ProspectID"] for r in out.records["leads"]] == [
        r["Value"] for i in tape_of("leads")["interactions"] for x in i["response"]["json"]["Leads"]
        for r in x["LeadPropertyList"] if r["Attribute"] == "ProspectID"
    ]  # fmt: skip


@pytest.mark.parametrize("raw", [{}, {"LeadPropertyList": "x"}, {"LeadPropertyList": [{"Value": 1}]}])
def test_a_lead_that_is_not_a_list_of_attributes_fails_the_stream(raw: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="attributes"):
        lead_record(raw)
    answer = {"RecordCount": 1, "Leads": [raw]}
    tape = cassette(
        "leadsquared", interaction(LEADS, method="POST", request_json=FIRST, json=answer), reference=DOCS
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("leads",))
    assert (caught.value.reason, caught.value.stream) == ("vendor_error", "leads")


def test_the_next_sync_asks_from_the_cursor_and_drops_the_boundary_it_read() -> None:
    newest, later = lead("L3", "2026-01-20 11:15:00"), lead("L4", "2026-03-01 09:00:00")
    body = lead_body("2026-01-20T11:15:00Z", "2026-03-10T00:00:00Z")
    tape = cassette(
        "leadsquared",
        interaction(LEADS, method="POST", request_json=body, json={"RecordCount": 2, "Leads": [newest, later]}),
        interaction(LEADS, method="POST", request_json={**body, "Paging": {"PageIndex": 2, "PageSize": 1000}},
                    json={"RecordCount": 2, "Leads": []}),
        reference=DOCS,
    )  # fmt: skip
    before = StreamState("2026-01-20 11:15:00", frozenset({record_key({"ProspectID": "L3"}, ["ProspectID"])}))
    out, unplayed = read(tape, streams=("leads",), state={"leads": before})
    assert unplayed == [] and [r["ProspectID"] for r in out.records["leads"]] == ["L4"]
    assert out.states["leads"].cursor == "2026-03-01 09:00:00"


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


def test_refused_keys_end_the_stream_as_unauthorized() -> None:
    error = {"Status": "Error", "ExceptionType": "MXInvalidCredentialsException", "ExceptionMessage": "words"}
    refused = interaction(LEADS, method="POST", request_json=FIRST, status=401, json=error)
    tape = cassette("leadsquared", refused, reference=DOCS)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("leads",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == ("unauthorized", "leads", 401)


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_users() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert LeadSquared(session).check(config()).ok
    assert replay.unplayed() == []


@pytest.mark.parametrize(("status", "reason"), [(401, "unauthorized"), (429, "rate_limited")])
def test_a_check_says_why_it_failed(status: int, reason: str) -> None:
    error = {"Status": "Error", "Message": "words"}
    refused = interaction("/v2/UserManagement.svc/Users.Get", status=status, json=error)
    tape = cassette("leadsquared", refused, reference=DOCS)
    session, _ = replay_session(tape, attempts=1)
    result = LeadSquared(session).check(config())
    assert (result.ok, result.reason) == (False, reason)


def test_a_check_without_both_keys_or_a_host_asks_nothing() -> None:
    for cfg in (config(secret=None), config(host=None)):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert LeadSquared(session).check(cfg).reason == "invalid_settings"
        assert replay.calls == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(LeadSquared, config(), CASSETTES, now=NOW) == []
