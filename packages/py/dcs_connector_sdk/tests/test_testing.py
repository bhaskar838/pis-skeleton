"""The helpers connector tests use: interactions as files hold them, and a read's events sorted out."""

from __future__ import annotations

from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import LogEvent, Page, RecordBatch, StateCheckpoint


def test_an_interaction_is_built_as_a_cassette_file_holds_it() -> None:
    assert interaction(
        "/v1/x", {"a": "1"}, method="POST", status=204, request_headers={"Authorization": "Bearer cassette"}
    ) == {
        "request": {
            "method": "POST",
            "path": "/v1/x",
            "query": {"a": "1"},
            "headers": {"Authorization": "Bearer cassette"},
        },
        "response": {"status": 204},
        "repeat": False,
    }
    assert interaction("/v1/x")["response"] == {"status": 200, "json": {}}
    assert interaction("/v1/x", body="ok", headers={"Content-Type": "text/plain"})["response"] == {
        "status": 200,
        "headers": {"Content-Type": "text/plain"},
        "body": "ok",
    }


def test_a_replay_session_answers_plain_http_too() -> None:
    session, replay = replay_session(cassette("acme", interaction("/v1/x", json={"ok": True})))
    assert session.get("http://simulator:8080/v1/x").json() == {"ok": True}
    assert replay.unplayed() == []


def test_collect_sorts_events_by_kind_and_keeps_their_order() -> None:
    page = Page("orders", 1, 200, "application/json", b"[]")
    out = collect(
        [
            RecordBatch("orders", ({"id": "1"},), page),
            RecordBatch("orders", ({"id": "2"},), None),  # records from a webhook: no page
            LogEvent("info", "records_read_again", "orders", 1),
            StateCheckpoint("orders", StreamState(5)),
        ]
    )
    assert out.records == {"orders": [{"id": "1"}, {"id": "2"}]}
    assert out.pages == {"orders": [page]}
    assert out.states == {"orders": StreamState(5)}
    assert out.logs == [LogEvent("info", "records_read_again", "orders", 1)]
    assert out.order == ["batch:orders", "batch:orders", "log:records_read_again", "state:orders"]
