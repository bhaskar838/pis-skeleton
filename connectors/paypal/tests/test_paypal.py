"""The PayPal connector against its synthetic cassettes (P4-T7g, ADR-0135), replayed on dlt's retrying session."""

from __future__ import annotations

import base64
import dataclasses
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_paypal import PayPal, TransactionWindows, search_range
from dcs_connector_paypal.connector import _Token
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import CheckResult, ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
BASIC = "Basic " + base64.b64encode(b"cassette-client-id:cassette-client-secret").decode()
BEARER = {"Authorization": "Bearer A21AAcassette-access-token"}
FIELDS = {"fields": "transaction_info,payer_info", "page_size": "500", "balance_affecting_records_only": "Y"}
SEARCH = "/v1/reporting/transactions"
FIRST_WINDOW = {
    **FIELDS,
    "start_date": "2023-03-11T00:00:00Z",
    "end_date": "2023-04-11T00:00:00Z",
    "page": "1",
}


def config(environment: str | None = None, secret: str | None = "cassette-client-secret") -> ResolvedConfig:  # noqa: S107
    credentials = {"client_id": "cassette-client-id"} | ({"client_secret": secret} if secret else {})
    return ResolvedConfig(
        settings={"environment": environment} if environment else {},
        auth_type="api_key_pair",
        credentials=credentials,
    )


def token(lifetime: int = 32400) -> dict[str, Any]:
    return interaction("/v1/oauth2/token", method="POST", request_headers={"Authorization": BASIC},
                       json={"access_token": "A21AAcassette-access-token", "token_type": "Bearer",
                             "expires_in": lifetime})  # fmt: skip


def found(rows: list[dict[str, Any]], pages: int = 1) -> dict[str, Any]:
    return {"transaction_details": rows, "page": 1, "total_items": len(rows), "total_pages": pages}


def txn(tid: str, updated: str) -> dict[str, Any]:
    return {
        "transaction_info": {"transaction_id": tid, "transaction_updated_date": updated},
        "payer_info": {},
    }


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_one_stream_by_last_change_and_a_client_pair() -> None:
    spec = PayPal().spec()
    assert [s["name"] for s in spec["streams"]] == ["transactions"]
    assert spec["streams"][0]["cursor_field"] == "transaction_info.transaction_updated_date"
    assert spec["streams"][0]["primary_key"] == ["transaction_info.transaction_id"]
    assert [a["type"] for a in spec["auth"]] == ["api_key_pair"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found_ep,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "paypal"]
    assert found_ep.load() is PayPal


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_fake_credentials(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "paypal" and tape.synthetic
    assert tape.reference is not None and tape.reference.startswith("https://developer.paypal.com/api/")
    assert scrub_errors(tape) == []


def test_live_or_sandbox_as_the_owner_says() -> None:
    spec = PayPal().spec()
    assert PayPal.base_for(spec, config()) == "https://api-m.paypal.com"
    assert PayPal.base_for(spec, config("sandbox")) == "https://api-m.sandbox.paypal.com"
    assert (
        PayPal.base_for(spec, dataclasses.replace(config(), base_url="http://sim/api/paypal"))
        == "http://sim/api/paypal"
    )
    with pytest.raises(ConnectorError):
        PayPal.base_for(spec, config("staging"))


# ------------------------------------------------------------------------------------------------- the range
def test_a_first_sync_searches_three_years_back_and_the_next_from_the_cursor() -> None:
    assert search_range(None, "2026-03-10T00:00:00Z") == {"start_date": "2023-03-11T00:00:00Z",
                                                          "end_date": "2026-03-10T00:00:00Z"}  # fmt: skip
    assert (
        search_range("2026-01-25T10:15:00.500000Z", "2026-03-10T00:00:00Z")["start_date"]
        == "2026-01-25T10:15:00Z"
    )


def test_the_windows_are_31_days_each_page_by_page() -> None:
    request = requests.Request("GET", "https://x", params={"start_date": "2026-01-01T00:00:00Z",
                                                          "end_date": "2026-03-10T00:00:00Z"})  # fmt: skip
    walk = TransactionWindows()
    walk.init_request(request)
    seen = [(request.params["start_date"], request.params["end_date"], request.params["page"])]

    def answer(pages: int) -> requests.Response:
        r = requests.Response()
        r._content = f'{{"total_pages": {pages}}}'.encode()
        return r

    for pages in (2, 2, 0, 1):
        walk.update_state(answer(pages))
        if walk.has_next_page:
            walk.update_request(request)
            seen.append((request.params["start_date"], request.params["end_date"], request.params["page"]))
    assert seen == [
        ("2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "1"),
        ("2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "2"),
        ("2026-02-01T00:00:00Z", "2026-03-04T00:00:00Z", "1"),
        ("2026-03-04T00:00:00Z", "2026-03-10T00:00:00Z", "1"),
    ]
    assert not walk.has_next_page
    bad = requests.Response()
    bad._content = b"{}"
    with pytest.raises(ValueError, match="total_pages"):
        walk.update_state(bad)


# --------------------------------------------------------------------------------------------------- reading
def test_a_first_sync_gets_a_token_and_walks_three_years_of_windows() -> None:
    session, replay = replay_session(load(CASSETTES / "transactions.json"))
    out = collect(PayPal(session, clock=lambda: NOW).read(config(), [StreamSelection("transactions")], {}))
    assert replay.unplayed() == []
    assert [r["transaction_info"]["transaction_id"] for r in out.records["transactions"]] == [
        "5TY05013RG002845M", "8BC91740H8322804B", "2HK51163UM6342312",
    ]  # fmt: skip
    assert out.states["transactions"].cursor == "2026-01-25T10:15:00+0000"
    assert [m for m, p, _ in replay.calls if p == "/v1/oauth2/token"] == [
        "POST"
    ]  # one token for the whole read


def test_the_next_sync_searches_from_the_cursor_and_drops_what_it_read() -> None:
    seen, later = txn("A1", "2026-01-25T10:15:00+0000"), txn("B2", "2026-03-01T08:00:00+0000")
    range_ = {**FIELDS, "start_date": "2026-01-25T10:15:00Z", "page": "1"}
    tape = cassette(
        "paypal", token(),
        interaction(SEARCH, {**range_, "end_date": "2026-02-25T10:15:00Z"}, request_headers=BEARER, json=found([seen])),
        interaction(SEARCH, {**FIELDS, "start_date": "2026-02-25T10:15:00Z", "end_date": "2026-03-10T00:00:00Z",
                             "page": "1"}, request_headers=BEARER, json=found([later])),
        reference="https://developer.paypal.com/api/transaction-search/v1/search-get",
    )  # fmt: skip
    before = StreamState(
        "2026-01-25T10:15:00+0000", frozenset({record_key(seen, ["transaction_info.transaction_id"])})
    )
    session, replay = replay_session(tape)
    out = collect(PayPal(session, clock=lambda: NOW).read(config(), [StreamSelection("transactions")],
                                                          {"transactions": before}))  # fmt: skip
    assert replay.unplayed() == [] and [
        r["transaction_info"]["transaction_id"] for r in out.records["transactions"]
    ] == ["B2"]


def test_a_lapsed_token_is_got_again() -> None:
    now = [0.0]
    tape = cassette(
        "paypal", token(120), token(120), reference="https://developer.paypal.com/api/rest/authentication/"
    )
    session, replay = replay_session(tape)
    auth = _Token(PayPal(session), config(), clock=lambda: now[0])
    assert auth.fresh() == "A21AAcassette-access-token" and auth.fresh() == "A21AAcassette-access-token"
    now[0] = 61.0  # past expires_in, less a minute
    auth.fresh()
    assert len(replay.calls) == 2 and repr(auth) == "_Token(...)"


@pytest.mark.parametrize(
    ("status", "answer", "reason"),
    [
        (
            401,
            {"error": "invalid_client", "error_description": "Client Authentication failed"},
            "unauthorized",
        ),
        (200, {"token_type": "Bearer"}, "vendor_error"),
    ],
)
def test_refused_credentials_fail_the_check_and_the_stream(
    status: int, answer: dict[str, Any], reason: str
) -> None:
    tape = cassette("paypal", interaction("/v1/oauth2/token", method="POST", status=status, json=answer, repeat=True),
                    reference="https://developer.paypal.com/api/rest/authentication/")  # fmt: skip
    session, _ = replay_session(tape, attempts=1)
    assert PayPal(session).check(config()) == CheckResult(False, reason)  # type: ignore[arg-type]
    session, _ = replay_session(tape, attempts=1)
    with pytest.raises(ConnectorError) as caught:
        collect(PayPal(session, clock=lambda: NOW).read(config(), [StreamSelection("transactions")], {}))
    assert caught.value.reason == reason


def test_a_search_without_the_scope_is_forbidden() -> None:
    error = {"name": "NOT_AUTHORIZED", "message": "Authorization failed due to insufficient permissions."}
    tape = cassette(
        "paypal",
        token(),
        interaction(SEARCH, FIRST_WINDOW, status=403, json=error, repeat=True),
        reference="https://developer.paypal.com/api/rest/responses/",
    )
    session, _ = replay_session(tape, attempts=1)
    with pytest.raises(ConnectorError) as caught:
        collect(PayPal(session, clock=lambda: NOW).read(config(), [StreamSelection("transactions")], {}))
    assert (caught.value.reason, caught.value.status) == ("forbidden", 403)


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_gets_a_token_and_without_a_secret_asks_nothing() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert PayPal(session).check(config()).ok and replay.unplayed() == []
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert PayPal(session).check(config(secret=None)).reason == "invalid_settings" and replay.calls == []

    class Down(requests.adapters.BaseAdapter):
        def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
            raise requests.ConnectionError("no route")

        def close(self) -> None:
            return None

    down = requests.Session()
    down.mount("https://", Down())
    assert PayPal(down).check(config()) == CheckResult(False, "unreachable")


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(PayPal, config(), CASSETTES, now=NOW) == []
