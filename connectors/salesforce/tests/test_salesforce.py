"""The Salesforce connector against its synthetic cassettes (P4-T7c, ADR-0130), replayed on dlt's retrying session:
the REST query for most streams, the Bulk API 2.0 for tasks and events."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import requests

from dcs_connector_salesforce import API, BULK, OBJECTS, NextRecords, Salesforce, soql
from dcs_connector_salesforce import connector as module
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.oauth import load_providers
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
STREAMS = ("accounts", "contacts", "leads", "opportunities", "products", "users", "cases", "tasks", "events")
TOKEN = "cassette-access-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
GUIDES = "https://resources.docs.salesforce.com/latest/latest/en-us/sfdc/pdf/"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
ORG = "https://northwind-fitness.my.salesforce.com"
JOB = "750Hs00000JTASAIAQ"


def config(token: str | None = TOKEN, instance_url: str | None = ORG) -> ResolvedConfig:
    credentials = {"access_token": token} if token is not None else {}
    if instance_url is not None:
        credentials["instance_url"] = instance_url
    return ResolvedConfig(settings={}, auth_type="oauth2", credentials=credentials)


def connector(session: requests.Session, naps: list[float] | None = None) -> Salesforce:
    return Salesforce(session, clock=lambda: NOW, sleep=(naps.append if naps is not None else lambda s: None))


def read(*cassettes: Cassette, streams: tuple[str, ...], state: dict[str, StreamState] | None = None,
         full_refresh: bool = False, naps: list[float] | None = None) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*cassettes)
    events = connector(session, naps).read(
        config(), [StreamSelection(s, full_refresh=full_refresh) for s in streams], state or {}
    )
    return collect(events), replay.unplayed()


def tape_of(stream: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((CASSETTES / f"{stream}.json").read_text(encoding="utf-8"))
    return doc


def ids(stream: str) -> list[str]:
    if stream in BULK:
        bodies = [i["response"]["body"] for i in tape_of(stream)["interactions"] if "body" in i["response"]]
        return [line.split(",")[0].strip('"') for b in bodies for line in b.splitlines()[1:]]
    return [r["Id"] for i in tape_of(stream)["interactions"] for r in i["response"]["json"]["records"]]


def job(state: str) -> dict[str, Any]:
    return {"id": JOB, "operation": "query", "object": "Task", "state": state, "contentType": "CSV"}


def bulk(query: str, *results: tuple[str, str], states: tuple[str, ...] = ("JobComplete",)) -> Cassette:
    """A Bulk API query job's whole conversation: created, polled through ``states``, its result sets."""
    calls = [
        interaction(f"{API}/jobs/query", method="POST", request_json={"operation": "query", "query": query},
                    json=job("UploadComplete")),
        *(interaction(f"{API}/jobs/query/{JOB}", json=job(s)) for s in states),
    ]  # fmt: skip
    locator = None
    for text, after in results:
        query_params = {"maxRecords": "50000"} | ({"locator": locator} if locator else {})
        calls.append(
            interaction(
                f"{API}/jobs/query/{JOB}/results",
                query_params,
                body=text,
                request_headers={"Accept": "text/csv"},
                headers={"Content-Type": "text/csv", "Sforce-Locator": after},
            )
        )
        locator = after
    return cassette("salesforce", *calls, reference=GUIDES + "api_asynch.pdf")


TASK_HEADER = '"' + '","'.join(OBJECTS["tasks"][1]) + '"\n'


def task_row(rid: str, stamp: str) -> str:
    cells = [
        rid,
        "Call",
        "Completed",
        "",
        "",
        "",
        "",
        "",
        "true",
        "",
        "",
        "005Hs00000A1bcDIAR",
        stamp,
        stamp,
        stamp,
    ]
    return ",".join(f'"{c}"' if c else "" for c in cells) + "\n"


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_names_nine_streams_read_by_their_last_change() -> None:
    spec = Salesforce().spec()
    assert [s["name"] for s in spec["streams"]] == list(STREAMS)
    assert {s["cursor_field"] for s in spec["streams"]} == {"SystemModstamp"}
    assert {tuple(s["primary_key"]) for s in spec["streams"]} == {("Id",)}
    assert spec["auth"] == [{"type": "oauth2", "provider": "salesforce"}]
    assert set(OBJECTS) == set(STREAMS) and set(BULK) == {"tasks", "events"}


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "salesforce"]
    assert found.load() is Salesforce


def test_the_sign_in_asks_for_the_api_and_a_refresh_token() -> None:
    provider = load_providers()["salesforce"]
    assert provider.base_scopes == ("api", "refresh_token") and provider.pkce


def test_a_query_names_its_fields_and_the_cursor_and_never_a_description() -> None:
    for name, (_, fields) in OBJECTS.items():
        assert {"Id", "SystemModstamp"} <= set(fields) and len(set(fields)) == len(fields), name
        assert not [f for f in fields if "Description" in f or "Body" in f], name
    assert soql("products", None, ordered=True) == (
        "SELECT Id, Name, ProductCode, Family, IsActive, CreatedDate, LastModifiedDate, SystemModstamp FROM Product2"
        " ORDER BY SystemModstamp ASC"
    )
    assert soql("products", "2026-02-01T04:30:00.250000Z", ordered=False).endswith(
        "FROM Product2 WHERE SystemModstamp >= 2026-02-01T04:30:00Z"
    )  # to the second: the cursor drops what was read before


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_names_its_guide_and_holds_only_fake_tokens(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "salesforce" and tape.synthetic
    assert tape.reference in (GUIDES + "api_rest.pdf", GUIDES + "api_asynch.pdf")
    assert scrub_errors(tape) == []
    assert all(dict(i.headers).items() >= BEARER.items() for i in tape.interactions)


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {*STREAMS, "check"}


# --------------------------------------------------------------------------------------------- the address
def test_requests_go_to_the_orgs_own_address() -> None:
    spec = Salesforce().spec()
    assert Salesforce.base_for(spec, config()) == ORG
    for wrong in (None, "https://login.salesforce.com.evil.test", "http://northwind.my.salesforce.com"):
        assert Salesforce().settings_errors(config(instance_url=wrong)) == [
            "/credentials/instance_url: the sign-in's address"
        ]


def test_a_next_page_is_resolved_against_the_query_and_never_elsewhere() -> None:
    def next_url(base: str, reference: str) -> str:
        paginator = NextRecords()
        request = requests.Request("GET", f"{base}{API}/query", params={"q": "SELECT Id FROM Account"})
        response = requests.Response()
        response._content = json.dumps({"nextRecordsUrl": reference, "records": []}).encode()
        paginator.update_state(response, [])
        paginator.update_request(request)
        return str(request.url)

    assert next_url(ORG, f"{API}/query/01g-2000") == f"{ORG}{API}/query/01g-2000"
    assert next_url("http://sim/api/salesforce", f"{API}/query/01g-2000") == (
        f"http://sim/api/salesforce{API}/query/01g-2000"
    )  # the simulator's prefix stays
    for elsewhere in ("https://evil.test/x", "/services/data/v68.0/sobjects/User", "/other"):
        with pytest.raises(ValueError, match="outside"):
            next_url(ORG, elsewhere)


# ---------------------------------------------------------------------------------------- reading: the query
@pytest.mark.parametrize("stream", STREAMS)
def test_each_stream_reads_its_cassette_to_the_last_page(stream: str) -> None:
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,))
    assert unplayed == []
    assert [r["Id"] for r in out.records[stream]] == ids(stream)
    assert [p.sequence for p in out.pages[stream]] == [1, 2]
    stamps = [r["SystemModstamp"] for r in out.records[stream]]
    newest = max(stamps)
    assert out.states[stream].cursor == newest
    assert out.states[stream].boundary == frozenset(
        record_key(r, ["Id"]) for r in out.records[stream] if r["SystemModstamp"] == newest
    )


def test_the_next_sync_queries_from_the_cursor_to_the_second() -> None:
    newest = {"Id": "001A", "SystemModstamp": "2026-02-05T04:30:00.000+0000"}
    later = {"Id": "001B", "SystemModstamp": "2026-03-01T10:00:00.000+0000"}
    asked = {"q": soql("accounts", "2026-02-05T04:30:00Z", ordered=True)}
    tape = cassette("salesforce", interaction(f"{API}/query", asked, json={"totalSize": 2, "done": True,
                                                                          "records": [newest, later]}),
                    reference=GUIDES + "api_rest.pdf")  # fmt: skip
    before = StreamState("2026-02-05T04:30:00.000+0000", frozenset({record_key(newest, ["Id"])}))
    out, unplayed = read(tape, streams=("accounts",), state={"accounts": before})
    assert unplayed == [] and [r["Id"] for r in out.records["accounts"]] == ["001B"]
    assert out.states["accounts"].cursor == "2026-03-01T10:00:00.000+0000"


def test_relationships_and_numbers_keep_what_salesforce_wrote() -> None:
    out, _ = read(load(CASSETTES / "opportunities.json"), streams=("opportunities",))
    pilot = next(r for r in out.records["opportunities"] if r["Name"].startswith("Kumar"))
    assert str(pilot["Amount"]) == "125000.5" and pilot["IsWon"] is False
    assert pilot["attributes"]["type"] == "Opportunity"


def test_every_stream_in_one_read() -> None:
    out, unplayed = read(*(load(CASSETTES / f"{s}.json") for s in STREAMS), streams=STREAMS)
    assert unplayed == []
    assert [o for o in out.order if o.startswith("state:")] == [f"state:{s}" for s in STREAMS]


@pytest.mark.parametrize(("status", "code", "reason"), [
    (401, "INVALID_SESSION_ID", "unauthorized"),
    (403, "REQUEST_LIMIT_EXCEEDED", "forbidden"),
    (403, "API_DISABLED_FOR_ORG", "forbidden"),
])  # fmt: skip
def test_a_refused_query_ends_the_stream_by_reason(status: int, code: str, reason: str) -> None:
    error = [{"message": "words Salesforce wrote", "errorCode": code}]
    asked = {"q": soql("cases", None, ordered=True)}
    tape = cassette("salesforce", interaction(f"{API}/query", asked, status=status, json=error),
                    reference=GUIDES + "api_rest.pdf")  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("cases",))
    assert (caught.value.reason, caught.value.stream, caught.value.status) == (reason, "cases", status)


# ---------------------------------------------------------------------------------------- reading: the Bulk API
@pytest.mark.parametrize("stream", BULK)
def test_a_bulk_stream_creates_a_job_polls_it_and_reads_its_result_sets(stream: str) -> None:
    naps: list[float] = []
    out, unplayed = read(load(CASSETTES / f"{stream}.json"), streams=(stream,), naps=naps)
    assert unplayed == [] and naps == [module.POLL_S]  # one wait, between the two polls
    assert [p.content_type for p in out.pages[stream]] == ["text/csv", "text/csv"]
    first = out.records[stream][0]
    assert all(
        isinstance(v, str) or v is None for v in first.values()
    )  # CSV: text, and an empty field is null
    assert "attributes" not in first


def test_a_bulk_job_asks_with_no_order_so_salesforce_can_split_it() -> None:
    body = tape_of("tasks")["interactions"][0]["request"]["json"]
    assert body == {"operation": "query", "query": soql("tasks", None, ordered=False)}
    assert "ORDER BY" not in body["query"]


def test_the_cursor_of_a_bulk_stream_is_the_newest_change_in_any_order() -> None:
    older, newer = "2026-03-01T10:00:00.000+0000", "2026-03-02T10:00:00.000+0000"
    start = "2026-02-05T04:30:00.000+0000"
    tape = bulk(soql("tasks", "2026-02-05T04:30:00Z", ordered=False),
                (TASK_HEADER + task_row("00T1", newer) + task_row("00T2", start), "MTAw"),
                (TASK_HEADER + task_row("00T3", older), "null"),
                states=("InProgress", "InProgress", "JobComplete"))  # fmt: skip
    before = StreamState(start, frozenset({record_key({"Id": "00T2"}, ["Id"])}))
    naps: list[float] = []
    out, unplayed = read(tape, streams=("tasks",), state={"tasks": before}, naps=naps)
    assert unplayed == [] and len(naps) == 2
    assert [r["Id"] for r in out.records["tasks"]] == ["00T1", "00T3"]  # the boundary read before is dropped
    assert out.states["tasks"].cursor == newer
    assert [p.sequence for p in out.pages["tasks"]] == [1, 2]


@pytest.mark.parametrize("state", ["Failed", "Aborted"])
def test_a_failed_or_aborted_job_fails_the_stream(state: str) -> None:
    tape = bulk(soql("tasks", None, ordered=False), states=(state,))
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("tasks",))
    assert (caught.value.reason, caught.value.stream) == ("vendor_error", "tasks")


def test_a_job_that_never_completes_fails_the_stream_after_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "POLLS", 3)
    tape = bulk(soql("tasks", None, ordered=False), states=("InProgress",) * 3)
    session, replay = replay_session(tape)
    events: list[Any] = []

    def drain() -> None:
        events.extend(connector(session).read(config(), [StreamSelection("tasks")], {}))

    with pytest.raises(ConnectorError) as caught:
        drain()
    assert caught.value.reason == "vendor_error" and replay.unplayed() == []
    assert [e.code for e in events if hasattr(e, "code")] == ["bulk_job_too_slow"]


@pytest.mark.parametrize(("answer", "reason"), [
    ({"status": 401, "json": [{"errorCode": "INVALID_SESSION_ID", "message": "x"}]}, "unauthorized"),
    ({"status": 200, "json": {"id": "../../sobjects", "state": "UploadComplete"}}, "vendor_error"),
    ({"status": 200, "json": {"state": "UploadComplete"}}, "vendor_error"),
])  # fmt: skip
def test_a_job_salesforce_refuses_or_misdescribes_fails_the_stream(
    answer: dict[str, Any], reason: str
) -> None:
    tape = cassette(
        "salesforce",
        interaction(f"{API}/jobs/query", method="POST",
                    request_json={"operation": "query", "query": soql("events", None, ordered=False)}, **answer),
        reference=GUIDES + "api_asynch.pdf",
    )  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        read(tape, streams=("events",))
    assert (caught.value.reason, caught.value.stream) == (reason, "events")


def test_a_bulk_stream_out_of_reach_is_unreachable() -> None:
    class Down(requests.adapters.BaseAdapter):
        def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
            raise requests.ConnectionError("no route")

        def close(self) -> None:
            return None

    session = requests.Session()
    session.mount("https://", Down())
    with pytest.raises(ConnectorError) as caught:
        collect(connector(session).read(config(), [StreamSelection("events")], {}))
    assert (caught.value.reason, caught.value.stream) == ("unreachable", "events")


def test_a_bulk_api_stream_without_a_cursor_is_refused() -> None:
    from dcs_connector_sdk.rest import RestStream

    whole = type(
        "Whole",
        (Salesforce,),
        {
            "STREAMS": {**Salesforce.STREAMS, "tasks": RestStream(f"{API}/query", "records", "single_page")},
            "SPEC_DOC": Salesforce().spec(),
        },
    )
    with pytest.raises(ConnectorError) as caught:
        collect(
            whole(requests.Session(), sleep=lambda s: None).read(config(), [StreamSelection("tasks")], {})
        )
    assert caught.value.reason == "vendor_error"


# ----------------------------------------------------------------------------------------------------- check
def test_a_check_reads_the_orgs_limits() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Salesforce(session).check(config()).ok
    assert replay.unplayed() == []


def test_a_check_without_a_token_or_an_address_asks_nothing() -> None:
    for cfg in (config(None), config(instance_url=None)):
        session, replay = replay_session(load(CASSETTES / "check.json"))
        assert Salesforce(session).check(cfg).reason == "invalid_settings"
        assert replay.calls == []


def test_the_simulators_address_wins_and_the_token_never_shows() -> None:
    sim = dataclasses.replace(config(), base_url="http://sim/api/salesforce")
    assert Salesforce.base_for(Salesforce().spec(), sim) == "http://sim/api/salesforce"
    auth = Salesforce().auth(config())
    assert TOKEN not in repr(auth) and repr(auth) == "_Bearer(...)"


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Salesforce, config(), CASSETTES, now=NOW) == []
