"""The Razorpay connector against its synthetic cassettes (P4-T7a), replayed on dlt's retrying session."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_razorpay import INVALID_KEY, Razorpay
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection
from dcs_connector_sdk.webhooks import parse_event, verify

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("payments", "orders", "refunds", "settlements", "invoices", "customers", "subscriptions")
START = "1767225600"  # the cassettes' start date, 2026-01-01
DOCS = "https://razorpay.com/docs/api/payments/fetch-all-payments/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)


def config(**settings: Any) -> ResolvedConfig:
    return ResolvedConfig(
        settings={"start_date": "2026-01-01", **settings},
        auth_type="api_key_pair",
        credentials={"key_id": "rzp_test_cassette", "key_secret": "cassette-secret"},
    )


def read(*cassettes: Cassette, streams: tuple[str, ...], cfg: ResolvedConfig | None = None,
         state: dict[str, StreamState] | None = None) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = Razorpay(session, clock=lambda: NOW).read(
        cfg or config(), [StreamSelection(s) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def page(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"entity": "collection", "count": len(items), "items": items}


def test_the_spec_names_seven_streams_and_a_key_pair() -> None:
    spec = Razorpay().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert [s["name"] for s in spec["streams"] if not s["default"]] == ["subscriptions"]
    assert [s["name"] for s in spec["streams"] if s["cursor_field"] is None] == ["customers"]
    (auth,) = spec["auth"]
    assert auth["type"] == "api_key_pair"
    assert [(f["name"], f["secret"]) for f in auth["fields"]] == [("key_id", False), ("key_secret", True)]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "razorpay"]
    assert found.load() is Razorpay


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_reference_and_holds_only_fake_keys(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "razorpay" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith("https://razorpay.com/docs/api/")
    assert scrub_errors(tape) == []


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_empty_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    tape = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    items = tape["interactions"][0]["response"]["json"]["items"]
    assert [r["id"] for r in out.records[stream]] == [r["id"] for r in items]
    assert [p.sequence for p in out.pages[stream]] == [1, 2]
    state = out.states[stream]
    if stream == "customers":
        assert state == StreamState()
    else:
        newest = max(r["created_at"] for r in items)
        assert state.cursor == newest
        assert state.boundary == frozenset(record_key(r, ["id"]) for r in items if r["created_at"] == newest)


def test_amounts_and_times_keep_the_numbers_razorpay_wrote() -> None:
    out, _ = read(load(CASSETTES / "payments.json"), streams=("payments",))
    first = out.records["payments"][-1]
    assert first["amount"] == 129900 and isinstance(first["amount"], int)
    assert first["created_at"] == 1768026600
    assert first["acquirer_data"] == {"rrn": "601012345678", "upi_transaction_id": "AXIS0A1B2C3D4E5F"}


def test_every_stream_in_one_read() -> None:
    tapes = [load(CASSETTES / f"{s}.json") for s in STREAMS]
    out, unplayed = read(*tapes, streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


def test_the_next_sync_starts_at_the_cursor_and_drops_the_boundary_it_read() -> None:
    newest = {"id": "pay_A", "created_at": 1772700300, "amount": 100}
    later = {"id": "pay_B", "created_at": 1772800000, "amount": 200}
    tape = cassette(
        "razorpay",
        interaction(
            "/v1/payments", {"from": "1772700300", "count": "100", "skip": "0"}, json=page([later, newest])
        ),
        interaction("/v1/payments", {"from": "1772700300", "count": "100", "skip": "100"}, json=page([])),
        reference=DOCS,
    )
    before = StreamState(1772700300, frozenset({record_key(newest, ["id"])}))
    out, unplayed = read(tape, streams=("payments",), state={"payments": before})
    assert unplayed == []
    assert [r["id"] for r in out.records["payments"]] == ["pay_B"]
    assert out.states["payments"].cursor == 1772800000


def test_a_stream_without_a_start_date_reads_all_history() -> None:
    tape = cassette(
        "razorpay",
        interaction(
            "/v1/orders", {"count": "100", "skip": "0"}, json=page([{"id": "order_A", "created_at": 1}])
        ),
        interaction("/v1/orders", {"count": "100", "skip": "100"}, json=page([])),
        reference=DOCS,
    )
    cfg = ResolvedConfig(settings={}, auth_type="api_key_pair", credentials=config().credentials)
    out, unplayed = read(tape, streams=("orders",), cfg=cfg)
    assert unplayed == [] and [r["id"] for r in out.records["orders"]] == ["order_A"]


def test_pages_follow_by_skip_until_one_comes_back_empty() -> None:
    def items(start: int, n: int) -> list[dict[str, Any]]:
        return [{"id": f"pay_{i:04d}", "created_at": 1767225600 + i} for i in range(start, start + n)]

    query = {"from": START, "count": "100"}
    tape = cassette(
        "razorpay",
        interaction("/v1/payments", {**query, "skip": "0"}, json=page(items(100, 100))),
        interaction("/v1/payments", {**query, "skip": "100"}, json=page(items(0, 100))),
        interaction("/v1/payments", {**query, "skip": "200"}, json=page([])),
        reference=DOCS,
    )
    out, unplayed = read(tape, streams=("payments",))
    assert unplayed == []
    assert len(out.records["payments"]) == 200 and out.states["payments"].cursor == 1767225600 + 199


def test_subscriptions_are_asked_with_nothing_razorpay_refuses() -> None:
    session, replay = replay_session(load(CASSETTES / "subscriptions.json"))
    collect(Razorpay(session).read(config(), [StreamSelection("subscriptions")], {}))
    assert {k for _, _, query in replay.calls for k in query} <= {"plan_id", "from", "to", "count", "skip"}


def test_a_check_reads_one_payment_with_the_key_pair() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Razorpay(session).check(config()).ok
    assert replay.unplayed() == []


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (
            401,
            {"error": {"code": "BAD_REQUEST_ERROR", "description": "Authentication failed"}},
            "unauthorized",
        ),
        (400, {"error": {"code": "BAD_REQUEST_ERROR", "description": INVALID_KEY}}, "unauthorized"),
        (
            400,
            {"error": {"code": "BAD_REQUEST_ERROR", "description": "count must be at most 100"}},
            "vendor_error",
        ),
        (400, {"error": "not an object"}, "vendor_error"),
        (400, ["not", "an", "object"], "vendor_error"),
        (403, {"error": {"code": "BAD_REQUEST_ERROR", "description": "Access forbidden"}}, "forbidden"),
    ],
)
def test_a_check_says_why_it_failed(status: int, body: Any, reason: str) -> None:
    tape = cassette("razorpay", interaction("/v1/payments", {"count": "1"}, status=status, json=body),
                    reference="https://razorpay.com/docs/errors/")  # fmt: skip
    session, _ = replay_session(tape)
    result = Razorpay(session).check(config())
    assert (result.ok, result.reason) == (False, reason)


@pytest.mark.parametrize("body", ["<html>Bad Request</html>", "x" * (64 * 1024 + 1)])
def test_an_error_body_razorpay_did_not_write_is_a_vendor_error(body: str) -> None:
    tape = cassette("razorpay", interaction("/v1/payments", {"count": "1"}, status=400, body=body),
                    reference="https://razorpay.com/docs/errors/")  # fmt: skip
    session, _ = replay_session(tape)
    assert Razorpay(session).check(config()).reason == "vendor_error"


def test_a_bad_key_during_a_read_ends_the_stream_as_unauthorized() -> None:
    error = {"error": {"code": "BAD_REQUEST_ERROR", "description": INVALID_KEY}}
    tape = cassette(
        "razorpay",
        interaction("/v1/refunds", {"from": START, "count": "100", "skip": "0"}, status=400, json=error),
        reference="https://razorpay.com/docs/errors/",
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("refunds",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == ("unauthorized", "refunds", 400)
    assert INVALID_KEY not in str(caught.value)


def test_a_check_without_the_secret_asks_nothing() -> None:
    cfg = ResolvedConfig(settings={}, auth_type="api_key_pair", credentials={"key_id": "rzp_test_cassette"})
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Razorpay(session).check(cfg).reason == "invalid_settings"
    assert replay.calls == []


# -- webhooks (1.1.0, ADR-0127) ---------------------------------------------------------------------------------------
EVENTS = json.loads((CASSETTES.parent / "webhooks" / "events.json").read_text(encoding="utf-8"))


def test_webhooks_are_signed_with_the_sources_secret_over_the_body() -> None:
    hooks = Razorpay().spec()["webhooks"]
    assert hooks["signature"] == {
        "scheme": "hmac_sha256_body",
        "header": "X-Razorpay-Signature",
        "encoding": "hex",
        "secret": "source",
    }
    assert set(hooks["streams"]) == set(STREAMS) - {"customers"}  # customers have no events
    assert EVENTS["reference"].startswith("https://razorpay.com/docs/webhooks/")


def test_a_razorpay_signature_is_checked_over_the_raw_body() -> None:
    signature = Razorpay().spec()["webhooks"]["signature"]
    body = json.dumps(EVENTS["events"][0]).encode()
    secret = b"cassette-webhook-secret"
    good = hmac.new(secret, body, hashlib.sha256).hexdigest()  # as Razorpay's docs compute it
    assert verify(signature, secret, body, {"x-razorpay-signature": good})
    assert not verify(signature, secret, body + b" ", {"X-Razorpay-Signature": good})
    assert not verify(signature, b"another", body, {"X-Razorpay-Signature": good})
    assert not verify(signature, secret, body, {})


@pytest.mark.parametrize(
    ("index", "streams"),
    [
        (0, ["payments"]),
        (1, ["refunds", "payments"]),
        (2, ["payments", "orders"]),
        (3, ["settlements"]),
        (4, []),  # a virtual account: not a stream DCS reads
    ],
)
def test_each_entity_of_an_event_is_a_record_of_its_stream(index: int, streams: list[str]) -> None:
    event = parse_event(json.dumps(EVENTS["events"][index]).encode())
    records = list(Razorpay().webhook_records(event))
    assert [stream for stream, _ in records] == streams
    for stream, record in records:  # the entity the API lists, of the stream it names
        assert f"{record['entity']}s" == stream and stream in Razorpay().spec()["webhooks"]["streams"]


def test_an_events_entities_have_the_fields_the_stream_reads() -> None:
    """A payment that arrives by webhook fills the same Bronze columns as one the API lists, so the stream's
    mapping carries (ADR-0120)."""
    listed, _ = read(load(CASSETTES / "payments.json"), streams=("payments",))
    (stream, record), *_ = Razorpay().webhook_records(parse_event(json.dumps(EVENTS["events"][0]).encode()))
    assert stream == "payments" and set(record) == set(listed.records["payments"][0])
    assert isinstance(record["amount"], int) and record["amount"] == 49900


@pytest.mark.parametrize(
    "event",
    [
        [],
        {"entity": "collection", "items": []},
        {"entity": "event", "event": "payment.captured"},
        {"entity": "event", "payload": {"payment": {"id": "pay_x"}}},
        {"entity": "event", "payload": {"payment": "pay_x"}},
    ],
)
def test_an_event_that_is_not_what_razorpay_documents_is_refused(event: Any) -> None:
    with pytest.raises(ValueError):
        list(Razorpay().webhook_records(event))


def test_an_events_time_is_its_created_at() -> None:
    """When Razorpay says the event happened (ADR-0127): a batch is as old as its oldest event."""
    event = parse_event(json.dumps(EVENTS["events"][0]).encode())
    assert Razorpay().webhook_time(event) == datetime.fromtimestamp(1772000000, UTC)


@pytest.mark.parametrize("at", [None, "1772000000", 1772000000.5, True, 0, -5, 10**20])
def test_an_event_without_a_readable_time_is_refused(at: Any) -> None:
    event = {**EVENTS["events"][0], "created_at": at}
    with pytest.raises(ValueError):
        Razorpay().webhook_time(event)


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Razorpay, config(), CASSETTES, now=NOW) == []
