"""The Stripe connector against its synthetic cassettes (P4-T7g, ADR-0135), replayed on dlt's retrying session."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_stripe import OBJECTS, Stripe, StripePages
from dcs_connector_stripe.connector import API_VERSION

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
KEY = "rk_test_cassette0000000001"
HEADERS = {"Authorization": f"Bearer {KEY}", "Stripe-Version": API_VERSION}
DOCS = "https://docs.stripe.com/api/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)


def config(key: str | None = KEY) -> ResolvedConfig:
    return ResolvedConfig(settings={}, auth_type="api_key", credentials={"secret_key": key} if key else {})


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None
         ) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = Stripe(session, clock=lambda: NOW).read(
        config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def listed(data: list[dict[str, Any]], more: bool) -> dict[str, Any]:
    return {"object": "list", "url": "/v1/charges", "has_more": more, "data": data}


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_four_streams_read_by_creation_with_a_key() -> None:
    spec = Stripe().spec()
    assert [s["name"] for s in spec["streams"]] == list(OBJECTS)
    assert {s["cursor_field"] for s in spec["streams"]} == {"created"}
    assert [a["type"] for a in spec["auth"]] == ["api_key"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "stripe"]
    assert found.load() is Stripe


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_page_and_holds_only_fake_keys(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "stripe" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith(DOCS)
    assert scrub_errors(tape) == []
    assert all(dict(i.headers) == HEADERS for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*OBJECTS, "check"}


@pytest.mark.parametrize(
    "key", ["pk_live_abcdefgh123", "sk_prod_abcdefgh123", "sk_live_short", "rk_live_x y z"]
)
def test_only_a_secret_or_restricted_key_is_taken(key: str) -> None:
    assert "/credentials/secret_key: a secret or restricted key" in Stripe().settings_errors(config(key))
    assert Stripe().settings_errors(config()) == []


# --------------------------------------------------------------------------------------------------- reading
@pytest.mark.parametrize("stream", OBJECTS)
def test_each_stream_reads_its_cassette_page_after_page(stream: str) -> None:
    session, replay = replay_session(load(CASSETTES / f"{stream}.json"))
    out = collect(Stripe(session, clock=lambda: NOW).read(config(), [StreamSelection(stream)], {}))
    assert replay.unplayed() == [] and len(out.records[stream]) == 3
    assert out.states[stream].cursor == max(r["created"] for r in out.records[stream])
    first, second = (q for _, _, q in replay.calls)
    assert first == {"limit": "100"} and second == {
        "limit": "100",
        "starting_after": out.records[stream][1]["id"],
    }


def test_the_next_sync_asks_for_records_created_since_the_cursor() -> None:
    older, newer = {"id": "ch_1", "created": 1767600000}, {"id": "ch_2", "created": 1772366400}
    tape = cassette("stripe", interaction("/v1/charges", {"limit": "100", "created[gte]": "1767600000"},
                                          request_headers=HEADERS, json=listed([newer, older], False)),
                    reference=DOCS)  # fmt: skip
    before = StreamState(1767600000, frozenset({record_key(older, ["id"])}))
    out, unplayed = read(tape, streams=("charges",), state={"charges": before})
    assert unplayed == [] and [r["id"] for r in out.records["charges"]] == ["ch_2"]
    assert out.states["charges"].cursor == 1772366400


def test_amounts_stay_integers_in_the_smallest_unit() -> None:
    out, _ = read(load(CASSETTES / "charges.json"), streams=("charges",))
    assert [r["amount"] for r in out.records["charges"]] == [450000, 2999, 120050]


def test_the_paginator_stops_without_more_or_without_an_id() -> None:
    def answered(more: bool) -> requests.Response:
        r = requests.Response()
        r._content = b'{"has_more": true}' if more else b'{"has_more": false}'
        return r

    pages = StripePages()
    pages.update_state(answered(True), [{"id": "x"}])
    assert pages.has_next_page and pages.after == "x"
    for more, data in ((False, [{"id": "y"}]), (True, []), (True, [{"no": "id"}])):
        pages = StripePages()
        pages.update_state(answered(more), data)
        assert not pages.has_next_page


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthorized"), (403, "forbidden"), (429, "rate_limited")]
)
def test_a_refused_list_ends_the_stream_by_reason(status: int, reason: str) -> None:
    error = {"error": {"type": "invalid_request_error", "message": "words Stripe wrote"}}
    tape = cassette("stripe", interaction("/v1/refunds", {"limit": "100"}, status=status, json=error, repeat=True),
                    reference=DOCS)  # fmt: skip
    session, _ = replay_session(tape, attempts=1)
    with pytest.raises(ConnectorError) as caught:
        collect(Stripe(session, clock=lambda: NOW).read(config(), [StreamSelection("refunds")], {}))
    assert (caught.value.reason, caught.value.stream) == (reason, "refunds")


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in OBJECTS), streams=OBJECTS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in OBJECTS]


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_lists_one_customer_and_the_key_never_shows() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Stripe(session).check(config()).ok and replay.unplayed() == []
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Stripe(session).check(config(None)).reason == "invalid_settings" and replay.calls == []
    auth = Stripe().auth(config())
    assert KEY not in repr(auth) and repr(auth) == "_Bearer(...)"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Stripe, config(), CASSETTES, now=NOW) == []
