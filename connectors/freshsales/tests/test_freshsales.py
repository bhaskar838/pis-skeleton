"""The Freshsales connector against its synthetic cassettes (P4-T7d, ADR-0131), replayed on dlt's retrying session."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_freshsales import VIEWS, Freshsales
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("contacts", "sales_accounts", "deals", "sales_activities")
KEY = "cassette-api-key"
HEADER = {"Authorization": f"Token token={KEY}"}
DOCS = "https://developers.freshworks.com/crm/api/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
ALIAS = "northwind-fitness.myfreshworks.com"


def config(alias: Any = ALIAS, key: str | None = KEY) -> ResolvedConfig:
    return ResolvedConfig(
        settings={"bundle_alias": alias} if alias is not None else {},
        auth_type="api_key",
        credentials={"api_key": key} if key is not None else {},
    )


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None
         ) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = Freshsales(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def rows(stream: str) -> list[dict[str, Any]]:
    doc = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    return [r for i in doc["interactions"] for r in i["response"]["json"].get(stream, [])]


def filters(*views: tuple[Any, str]) -> dict[str, Any]:
    return {
        "filters": [{"id": i, "name": n, "model_class_name": "Deal", "is_default": False} for i, n in views]
    }


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_four_streams_read_whole_with_an_api_key() -> None:
    spec = Freshsales().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert all(s["cursor_field"] is None for s in spec["streams"])
    assert [a["type"] for a in spec["auth"]] == ["api_key"]
    assert spec["config_schema"]["required"] == ["bundle_alias"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "freshsales"]
    assert found.load() is Freshsales


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_reference_and_holds_only_fake_keys(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "freshsales" and tape.synthetic and tape.reference == DOCS
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == HEADER for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_accounts_bundle_alias() -> None:
    spec = Freshsales().spec()
    assert Freshsales.base_for(spec, config()) == f"https://{ALIAS}/crm/sales"
    assert Freshsales.base_for(spec, config("acme.freshworks.com")) == "https://acme.freshworks.com/crm/sales"
    sim = dataclasses.replace(config(), base_url="http://sim/api/freshsales/crm/sales")
    assert Freshsales.base_for(spec, sim) == "http://sim/api/freshsales/crm/sales"
    for wrong in (None, "evil.test", "acme.myfreshworks.com.evil.test", "https://acme.myfreshworks.com", 7):
        with pytest.raises(ConnectorError):
            Freshsales.base_for(spec, config(wrong))
        assert Freshsales().settings_errors(config(wrong))


def test_the_key_goes_in_freshworks_token_header_never_shown() -> None:
    import requests

    auth = Freshsales().auth(config())
    assert (
        auth(requests.Request("GET", f"https://{ALIAS}").prepare()).headers["Authorization"]
        == HEADER["Authorization"]
    )
    assert KEY not in repr(auth) and repr(auth) == "_Token(...)"


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_empty_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    assert [r["id"] for r in out.records[stream]] == [r["id"] for r in rows(stream)]
    assert out.states[stream] == StreamState()


@pytest.mark.parametrize("stream", sorted(VIEWS))
def test_a_viewed_stream_reads_the_view_that_holds_every_record(stream: str) -> None:
    session, replay = replay_session(load(CASSETTES / f"{stream}.json"))
    collect(Freshsales(session, clock=lambda: NOW).read(config(), [StreamSelection(stream)], {}))
    entity, _ = VIEWS[stream]
    assert [(p, q) for _, p, q in replay.calls] == [
        (f"/crm/sales/api/{entity}/filters", {}),
        *((f"/crm/sales/api/{entity}/view/34", {"page": str(n)}) for n in (1, 2, 3)),
    ]


@pytest.mark.parametrize(
    "answer",
    [
        filters((31, "My Deals")),  # no view holds every deal
        filters((34, "All Deals"), (35, "All Deals")),
        filters(("34", "All Deals")),
        filters((True, "All Deals")),
    ],
)
def test_without_the_one_view_of_every_record_the_stream_fails(answer: dict[str, Any]) -> None:
    tape = cassette("freshsales", interaction("/crm/sales/api/deals/filters", json=answer), reference=DOCS)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("deals",))
    assert (caught.value.reason, caught.value.stream) == ("not_found", "deals")


@pytest.mark.parametrize("answer", [{"views": []}, [], {"filters": "all"}])
def test_list_views_not_where_the_reference_says_fail_the_stream(answer: Any) -> None:
    tape = cassette("freshsales", interaction("/crm/sales/api/deals/filters", json=answer), reference=DOCS)
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("deals",))
    assert (caught.value.reason, caught.value.stream) == ("vendor_error", "deals")


def test_a_refused_key_while_finding_the_view_ends_the_stream_as_unauthorized() -> None:
    error = {"errors": {"code": "unauthorized", "message": "words Freshworks wrote"}}
    tape = cassette("freshsales", interaction("/crm/sales/api/contacts/filters", status=401, json=error),
                    reference=DOCS)  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("contacts",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == (
        "unauthorized",
        "contacts",
        401,
    )


def test_values_keep_what_freshworks_wrote_and_lists_stay_lists() -> None:
    out, _ = read(load(CASSETTES / "contacts.json"), streams=("contacts",))
    meera = out.records["contacts"][0]
    assert (
        meera["emails"][0]["value"] == "meera.iyer@example.com" and meera["open_deals_amount"] == "450000.0"
    )
    deals, _ = read(load(CASSETTES / "deals.json"), streams=("deals",))
    assert [d["amount"] for d in deals.records["deals"]] == ["450000.0", "125000.5", None]


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_contacts_list_views() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Freshsales(session).check(config()).ok
    assert replay.unplayed() == []


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthorized"), (403, "forbidden"), (429, "rate_limited")]
)
def test_a_check_says_why_it_failed(status: int, reason: str) -> None:
    error = {"errors": {"code": "x", "message": "words Freshworks wrote"}}
    tape = cassette("freshsales", interaction("/crm/sales/api/contacts/filters", status=status, json=error),
                    reference=DOCS)  # fmt: skip
    session, _ = replay_session(tape, attempts=1)
    result = Freshsales(session).check(config())
    assert (result.ok, result.reason) == (False, reason)


def test_a_check_without_a_key_or_an_alias_asks_nothing() -> None:
    for cfg in (config(key=None), config(alias=None)):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert Freshsales(session).check(cfg).reason == "invalid_settings"
        assert replay.calls == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Freshsales, config(), CASSETTES, now=NOW) == []
