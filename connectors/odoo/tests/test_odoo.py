"""The Odoo connector against cassettes recorded from an Odoo 18 database on DCS's build server (P4-T7f, P4-T7h,
ADR-0134, ADR-0136), replayed on dlt's retrying session."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_odoo import MODELS, Odoo, OdooPages, odoo_record, odoo_time
from dcs_connector_odoo.connector import PAGE, rpc
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import CheckResult, ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = tuple(MODELS)
DOCS = "https://www.odoo.com/documentation/18.0/developer/reference/external_api.html"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
DB, LOGIN, KEY, UID = "northwind-fitness", "accounts@northwind.example.com", "cassette-api-key", 7
URL = "https://northwind-fitness.odoo.com"
RECORDED = {
    "partners": 4,
    "invoices": 3,
    "bills": 1,
    "payments": 1,
    "products": 2,
    "sale_orders": 2,
    "crm_leads": 3,
}
AUTH = rpc("common", "authenticate", [DB, LOGIN, KEY, {}])


def config(url: Any = URL, key: str | None = KEY) -> ResolvedConfig:
    settings = {"database": DB, "login": LOGIN} | ({"url": url} if url is not None else {})
    return ResolvedConfig(settings=settings, auth_type="api_key", credentials={"api_key": key} if key else {})


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None
         ) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = Odoo(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def signed_in(uid: Any = UID) -> dict[str, Any]:
    return interaction(
        "/jsonrpc", method="POST", request_json=AUTH, json={"jsonrpc": "2.0", "id": 1, "result": uid}
    )


def search(model: str, domain: list[Any], fields: tuple[str, ...], offset: int = 0) -> dict[str, Any]:
    kwargs = {"fields": list(fields), "offset": offset, "limit": PAGE, "order": "write_date asc, id asc"}
    return rpc("object", "execute_kw", [DB, UID, KEY, model, "search_read", [domain], kwargs])


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_seven_streams_read_by_their_last_change_at_a_typed_host() -> None:
    spec = Odoo().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert {s["cursor_field"] for s in spec["streams"]} == {"write_date"}
    assert [s["name"] for s in spec["streams"] if not s["default"]] == ["crm_leads"]
    assert spec["hosts"] == ["url"] and spec["config_schema"]["required"] == ["url", "database", "login"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "odoo"]
    assert found.load() is Odoo


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_a_recording_that_holds_only_the_fake_key(path: Path) -> None:
    """Recorded from an Odoo 18 database on DCS's build server (P4-Q1, ADR-0136): the key travels in each call's
    arguments, so every call names the fake one."""
    tape = load(path)
    assert tape.connector == "odoo" and not tape.synthetic and tape.reference == DOCS
    assert scrub_errors(tape) == []
    for item in tape.interactions:
        assert item.request_json is not None and KEY in item.request_json


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_https_address_the_owner_typed() -> None:
    spec = Odoo().spec()
    assert Odoo.base_for(spec, config(URL + "/")) == URL
    sim = dataclasses.replace(config(), base_url="http://sim/api/odoo")
    assert Odoo.base_for(spec, sim) == "http://sim/api/odoo"
    for wrong in (None, "http://northwind.odoo.com", "https://", "https://x.test/?a=1", 7):
        with pytest.raises(ConnectorError):
            Odoo.base_for(spec, config(wrong))


# ------------------------------------------------------------------------------------------------- the values
def test_a_record_turns_links_into_objects_and_false_into_null_but_for_booleans() -> None:
    record = odoo_record(frozenset({"active"}))
    raw = {"partner_id": [14, "Lotus"], "email": False, "active": False, "tags": [1, 2], "amount": 5}
    assert record(raw) == {"partner_id": {"id": 14, "name": "Lotus"}, "email": None, "active": False, "tags": [1, 2],
                           "amount": 5}  # fmt: skip
    assert odoo_time("2026-01-05T04:30:00.250000Z") == "2026-01-05 04:30:00" and odoo_time(None) is None


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_signs_in_and_reads_its_model(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == [] and len(out.records[stream]) == RECORDED[stream]
    newest = max(r["write_date"] for r in out.records[stream])
    assert out.states[stream].cursor == newest


def test_the_next_sync_asks_for_records_changed_since_the_cursor() -> None:
    model, domain, fields, _ = MODELS["sale_orders"]
    newest = {"id": 82, "name": "S00042", "write_date": "2026-01-08 04:30:00"}
    later = {"id": 84, "name": "S00044", "write_date": "2026-03-01 09:00:00"}
    asked = search(model, [*domain, ["write_date", ">=", "2026-01-08 04:30:00"]], fields)
    tape = cassette("odoo", signed_in(), interaction("/jsonrpc", method="POST", request_json=asked,
                                                     json={"result": [newest, later]}), reference=DOCS)  # fmt: skip
    before = StreamState("2026-01-08 04:30:00", frozenset({record_key(newest, ["id"])}))
    out, unplayed = read(tape, streams=("sale_orders",), state={"sale_orders": before})
    assert unplayed == [] and [r["id"] for r in out.records["sale_orders"]] == [84]
    assert out.states["sale_orders"].cursor == "2026-03-01 09:00:00"


def test_a_full_page_asks_for_the_next_and_a_short_one_ends() -> None:
    pages = OdooPages()
    request = requests.Request("POST", URL, json=search("res.partner", [], ("id",)))
    pages.update_state(requests.Response(), [{}] * PAGE)
    pages.update_request(request)
    assert request.json["params"]["args"][6]["offset"] == PAGE and pages.has_next_page
    pages.update_state(requests.Response(), [{}])
    assert not pages.has_next_page


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"result": False}, "unauthorized"),
        ({"error": {"code": 200, "message": "Odoo Server Error"}}, "vendor_error"),
        ({"result": "seven"}, "vendor_error"),
    ],
)
def test_a_refused_sign_in_fails_the_stream_and_the_check(answer: dict[str, Any], reason: str) -> None:
    tape = cassette("odoo", interaction("/jsonrpc", method="POST", request_json=AUTH, json=answer, repeat=True),
                    reference=DOCS)  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("partners",))
    assert (caught.value.reason, caught.value.stream) == (reason, "partners")
    session, _ = replay_session(tape)
    assert Odoo(session).check(config()) == CheckResult(False, reason)  # type: ignore[arg-type]


def test_an_error_answer_to_a_read_fails_the_stream() -> None:
    model, domain, fields, _ = MODELS["crm_leads"]
    tape = cassette(
        "odoo", signed_in(),
        interaction("/jsonrpc", method="POST", request_json=search(model, domain, fields),
                    json={"jsonrpc": "2.0", "id": 1, "error": {"message": "Object crm.lead doesn't exist"}}),
        reference=DOCS,
    )  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("crm_leads",))
    assert (caught.value.reason, caught.value.stream) == ("vendor_error", "crm_leads")


def test_every_default_stream_in_one_read() -> None:
    defaults = tuple(s for s in STREAMS if s != "crm_leads")
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in defaults), streams=defaults)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in defaults]


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_signs_in() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Odoo(session).check(config()).ok
    assert replay.unplayed() == []


def test_a_check_without_a_key_or_an_address_asks_nothing_and_one_out_of_reach_says_so() -> None:
    for cfg in (config(key=None), config(url="http://x.test")):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert Odoo(session).check(cfg).reason == "invalid_settings" and replay.calls == []

    class Down(requests.adapters.BaseAdapter):
        def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
            raise requests.ConnectionError("no route")

        def close(self) -> None:
            return None

    session = requests.Session()
    session.mount("https://", Down())
    assert Odoo(session).check(config()) == CheckResult(False, "unreachable")
    assert Odoo().auth(config()) is None  # the key goes in each call's arguments


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Odoo, config(), CASSETTES, now=NOW) == []
