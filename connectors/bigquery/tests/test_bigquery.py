"""The BigQuery connector against a stand-in for Google's API (``bigquery_api``)."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import requests
from bigquery_api import PROJECT, TOKEN, Google, Held, RefusedError, of
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from dcs_connector_bigquery import BigQuery
from dcs_connector_bigquery import client as client_module
from dcs_connector_sdk import live
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.contract_test import Fixture
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)

NOW = datetime(2026, 12, 24, 20, tzinfo=UTC)
MARCH = datetime(2026, 3, 1, tzinfo=UTC)
SIGNED_IN = ResolvedConfig({"project": PROJECT}, "oauth2", {"access_token": TOKEN})
KEYED = {"tableConstraints": {"primaryKey": {"columns": ["id"]}}}
ORDERS = [
    of("id", "INTEGER", "REQUIRED"),
    of("total", "NUMERIC"),
    of("updated_at", "TIMESTAMP"),
    of("lines", "RECORD", "REPEATED", [of("sku", "STRING"), of("qty", "INTEGER")]),
]


def order(n: int, at: datetime | None = None) -> dict[str, Any]:
    moved = at or MARCH + timedelta(hours=n)
    return {"id": n, "total": Decimal(n) / 4, "updated_at": moved, "lines": [{"sku": f"s{n}", "qty": n}]}


@pytest.fixture(scope="module")
def key_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem, plain = serialization.Encoding.PEM, serialization.NoEncryption()
    private = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, plain)
    public = key.public_key().public_bytes(pem, serialization.PublicFormat.SubjectPublicKeyInfo)
    return private.decode(), public.decode()


@pytest.fixture
def google(key_pair: tuple[str, str]) -> Iterator[Google]:
    api = Google(key_pair[1])
    api.put("shop", "orders", ORDERS, [order(n) for n in range(1, 8)], extra=dict(KEYED))
    yield api
    api.gone()


def service(key_pair: tuple[str, str], **changes: Any) -> ResolvedConfig:
    doc = {
        "type": "service_account",
        "project_id": PROJECT,
        "private_key": key_pair[0],
        "client_email": f"dcs-reader@{PROJECT}.iam.gserviceaccount.com",
        "token_uri": "https://elsewhere.example/token",
        **changes,
    }
    return ResolvedConfig({"project": PROJECT}, "api_key", {"service_account_key": json.dumps(doc)})


def connector(google: Google, **limits: Any) -> BigQuery:
    return BigQuery(google.session(), clock=lambda: NOW, limits=Limits(**limits))


def found(google: Google) -> dict[str, StreamDescriptor]:
    return {t.title: t for t in connector(google).discover(SIGNED_IN)}


class Read:
    def __init__(self, events: Any) -> None:
        self.records: list[dict[str, Any]] = []
        self.logs: list[tuple[str, int | None]] = []
        self.state: StreamState | None = None
        for event in events:
            if isinstance(event, RecordBatch):
                self.records += [dict(r) for r in event.records]
            elif isinstance(event, LogEvent):
                self.logs.append((event.code, event.count))
            elif isinstance(event, StateCheckpoint):
                self.state = StreamState.from_json(json.loads(json.dumps(event.state.to_json())))


def read(
    google: Google,
    title: str = "shop.orders",
    state: StreamState | None = None,
    *,
    by: Any = None,
    **choice: Any,
) -> Read:
    """One sync of one table, as its owner chose."""
    name = found(google)[title].name
    google.calls.clear()
    google.queries.clear()
    source = by or connector(google)
    return Read(source.read(SIGNED_IN, [StreamSelection(name, **choice)], {name: state} if state else {}))


def reason(*args: Any, **kwargs: Any) -> str:
    with pytest.raises(ConnectorError) as raised:
        read(*args, **kwargs)
    return raised.value.reason


def asked(google: Google) -> int:
    return len([q for q in google.queries if not q.get("dryRun")])


# ------------------------------------------------------------------------------------------------------ the contract
def test_it_keeps_the_contract(google: Google) -> None:
    table = google.held["shop", "orders"]
    google.put("shop", "notes", [of("text", "STRING")], [{"text": "a"}, {"text": None}])
    google.put("ga4", "events_20261222", [of("name", "STRING")], [{"name": "view"}])

    def touch(n: int) -> None:
        last = MARCH + timedelta(days=30)
        for i in range(1, n + 1):
            micros = int((last + timedelta(minutes=i)).timestamp()) * 1_000_000
            google.run(table, "UPDATE {t} SET updated_at = ? WHERE id = ?", micros, i)

    stream = found(google)["shop.orders"].name
    fixture = Fixture(
        cfg=SIGNED_IN, reach=google.session(), stream=stream, cursor="updated_at", touch=touch,
        owner=SIGNED_IN, wrote=google.other_than_reading,
    )  # fmt: skip
    assert contract_test.run(BigQuery, fixture, now=NOW) == []


def test_the_nightly_live_run_reads_some_of_its_tables(
    google: Google, key_pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    google.put("shop", "notes", [of("text", "STRING")], [{"text": "a"}, {"text": None}])
    monkeypatch.setattr(live.requests, "Session", google.session)
    account, out = service(key_pair), io.StringIO()
    env = {
        live.ENV: json.dumps(
            {
                "auth_type": account.auth_type,
                "settings": dict(account.settings),
                "credentials": dict(account.credentials),
            }
        )
    }
    assert live.main(["bigquery"], env, out) == 0, out.getvalue()
    assert out.getvalue() == (
        "check: ok\ndiscover: 2 tables\ntable 1: 7 records, then 0\ntable 2: 2 records, then 0\n"
    )


# -------------------------------------------------------------------------------------------------------- signing in
def test_a_service_accounts_key_signs_in(google: Google, key_pair: tuple[str, str]) -> None:
    source = connector(google)
    assert source.check(service(key_pair)).ok
    assert source.check(service(key_pair)).ok
    assert [p for m, p in google.calls if p == "/token"] == ["/token"]  # one token serves until it is old


def test_a_token_that_is_nearly_over_is_replaced(
    google: Google, key_pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = connector(google)
    assert source.check(service(key_pair)).ok
    assert source._token is not None
    source._token = (source._token[0], 0)
    assert source.check(service(key_pair)).ok
    assert len([p for m, p in google.calls if p == "/token"]) == 2


@pytest.mark.parametrize(
    "changes", [{"private_key": "not a key"}, {"type": "authorized_user"}, {"client_email": 5}]
)
def test_a_file_that_is_no_service_accounts_key(
    google: Google, key_pair: tuple[str, str], changes: dict[str, Any]
) -> None:
    result = connector(google).check(service(key_pair, **changes))
    assert (result.ok, result.reason) == (False, "invalid_settings")
    assert not google.calls


def test_a_key_that_is_not_json_is_named_without_its_value(google: Google) -> None:
    cfg = ResolvedConfig(
        {"project": PROJECT}, "api_key", {"service_account_key": '{"type": "service_account" oops'}
    )
    errors = connector(google).settings_errors(cfg)
    assert errors == ["/credentials/service_account_key: the whole file Google gave for the key"]
    with pytest.raises(ConnectorError, match="invalid_settings"):
        connector(google).headers(cfg)


def test_a_key_google_no_longer_takes(google: Google) -> None:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = other.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    assert connector(google).check(service((pem.decode(), ""))).reason == "unauthorized"


def test_a_token_address_that_fails_is_the_vendors_fault(
    google: Google, key_pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        google, "_token", lambda form: (_ for _ in ()).throw(RefusedError(503, "backendError"))
    )
    assert connector(google).check(service(key_pair)).reason == "vendor_error"
    monkeypatch.setattr(google, "_token", lambda form: {"unexpected": True})
    assert connector(google).check(service(key_pair)).reason == "vendor_error"


@pytest.mark.parametrize(
    ("status", "why", "said"),
    [
        (403, "accessDenied", "forbidden"),
        (403, "accessNotConfigured", "forbidden"),
        (403, "billingNotEnabled", "forbidden"),
        (403, "quotaExceeded", "rate_limited"),
        (403, "rateLimitExceeded", "rate_limited"),
        (400, "somethingNew", "vendor_error"),
        (404, "notFound", "not_found"),
        (503, "backendError", "vendor_error"),
    ],
)
def test_what_google_refuses_with(google: Google, status: int, why: str, said: str) -> None:
    google.refuse = lambda method, path: RefusedError(status, why)
    assert connector(google).check(SIGNED_IN).reason == said


def test_too_many_requests_are_waited_out(google: Google) -> None:
    refusals = iter([RefusedError(403, "rateLimitExceeded"), RefusedError(400, "jobRateLimitExceeded")])
    google.refuse = lambda method, path: next(refusals, None)
    assert connector(google).check(SIGNED_IN).ok


def test_a_project_whose_datasets_nobody_shared(key_pair: tuple[str, str]) -> None:
    assert connector(Google()).check(SIGNED_IN).reason == "not_found"
    elsewhere = replace(SIGNED_IN, settings={"project": "another-project"})
    assert connector(Google()).check(elsewhere).reason == "not_found"


def test_no_leave_to_ask_queries(google: Google) -> None:
    google.refuse = lambda method, path: (
        RefusedError(403, "accessDenied") if path.endswith("/queries") else None
    )
    assert connector(google).check(SIGNED_IN).reason == "forbidden"


def test_nobody_answers(google: Google) -> None:
    class Slow(Google):
        def send(self, *args: Any, **kwargs: Any) -> requests.Response:
            raise requests.ReadTimeout

    assert connector(Slow()).check(SIGNED_IN).reason == "timed_out"


# ------------------------------------------------------------------------------------------------------ what is there
def test_what_a_project_holds(google: Google) -> None:
    google.put(
        "shop", "customers",
        [of("id", "INTEGER", "REQUIRED"), of("name", "STRING"), of("_fivetran_synced", "TIMESTAMP")],
        [{"id": 1, "name": "A"}],
        extra={
            "tableConstraints": {
                "primaryKey": {"columns": ["id"]},
                "foreignKeys": [
                    {
                        "name": "fk",
                        "referencedTable": {"projectId": PROJECT, "datasetId": "shop", "tableId": "orders"},
                        "columnReferences": [{"referencingColumn": "id", "referencedColumn": "id"}],
                    }
                ],
            },
            "clustering": {"fields": ["_fivetran_synced"]},
        },
    )  # fmt: skip
    google.put("shop", "recent", [of("id", "INTEGER"), of("day", "DATE")], [], type="VIEW")
    google.put("ga4", "events_20261222", [of("name", "STRING")], [{"name": "old"}])
    google.put("ga4", "events_20261223", [of("name", "STRING"), of("value", "FLOAT")], [{"name": "new"}])
    google.put("ga4", "events_20261399", [of("name", "STRING")], [])  # no day: a table of its own
    there = found(google)
    assert list(there) == [
        "ga4.events_*",
        "ga4.events_20261399",
        "shop.customers",
        "shop.orders",
        "shop.recent",
    ]
    orders, customers, recent, events = (
        there[t] for t in ("shop.orders", "shop.customers", "shop.recent", "ga4.events_*")
    )
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("id",),
        ("updated_at",),
        7,
    )
    assert [(c.name, c.declared, c.nullable, c.cursor) for c in orders.columns] == [
        ("id", "INT64", False, "integer"),
        ("total", "NUMERIC", True, "number"),
        ("updated_at", "TIMESTAMP", True, "datetime"),
        ("lines", "ARRAY<STRUCT>", True, None),
    ]
    assert customers.cursor_candidates == ("_fivetran_synced",)
    assert customers.foreign_keys[0].referred_table == "orders"
    assert (recent.kind, recent.estimated_rows, recent.supports_incremental) == ("view", None, False)
    assert (events.primary_key, events.cursor_candidates) == (("_day", "_day_row"), ("_day",))
    assert [c.name for c in events.columns] == ["_day", "_day_row", "name", "value"]  # the last day's columns


def test_long_lists_are_read_to_their_end(google: Google) -> None:
    for n in range(5):
        google.put("shop", f"t{n}", [of("x", "STRING")], [])
    google.page = 2
    assert len(found(google)) == 6


def test_a_table_dcs_may_not_look_into(google: Google) -> None:
    google.refuse = lambda method, path: (
        RefusedError(403, "accessDenied") if path.endswith("/orders") else None
    )
    assert found(google)["shop.orders"].columns == ()
    google.refuse = lambda method, path: (
        RefusedError(500, "backendError") if path.endswith("/orders") else None
    )
    with pytest.raises(ConnectorError, match="vendor_error"):
        found(google)


def test_an_answer_that_is_not_what_is_documented(google: Google, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google, "_page", lambda items, listed, args: {items: [{"unexpected": True}]})
    with pytest.raises(ConnectorError, match="vendor_error"):
        connector(google).discover(SIGNED_IN)


# ------------------------------------------------------------------------------------------------------------ reading
def test_a_table_is_read_as_it_lies(google: Google) -> None:
    first = read(google, cursor="updated_at")
    assert [r["id"] for r in first.records] == [1, 2, 3, 4, 5, 6, 7]
    assert first.records[0] == {
        "id": 1,
        "total": "0.25",
        "updated_at": "2026-03-01T01:00:00+00:00",
        "lines": [{"_key": "1/lines/1", "_parent_key": "1", "sku": "s1", "qty": 1}],
    }
    assert first.state is not None
    assert (first.state.cursor, first.state.key) == ("2026-03-01T07:00:00+00:00", ("id",))
    assert asked(google) == 2  # the declared key's check and the cursor's highest value: no row by a query


def test_a_table_that_has_not_changed_is_left_alone(google: Google) -> None:
    first = read(google)
    again = read(google, state=first.state)
    assert (again.records, asked(google)) == ([], 0)
    assert again.state == first.state
    google.add(google.held["shop", "orders"], [order(8)])
    assert len(read(google, state=first.state).records) == 8


def test_rows_still_streaming_in_leave_a_table_without_a_mark(google: Google) -> None:
    google.held["shop", "orders"].extra["streamingBuffer"] = {"estimatedRows": "3"}
    first = read(google)
    assert first.state is not None
    assert first.state.mark is None
    assert len(read(google, state=first.state).records) == 7


def test_changes_are_read_by_one_query(google: Google) -> None:
    first = read(google, cursor="updated_at")
    google.add(google.held["shop", "orders"], [order(n) for n in (8, 9, 10)])
    changed = read(google, state=first.state, cursor="updated_at", by=connector(google, page_rows=2))
    assert [r["id"] for r in changed.records] == [7, 8, 9, 10]  # from the highest value, itself included
    assert asked(google) == 1
    query = google.queries[0]
    assert "FROM `shop`.`orders` AS `t`" in query["query"]
    assert "`updated_at` >= @p0" in query["query"]
    assert query["queryParameters"][0]["parameterValue"] == {"value": "2026-03-01 06:55:00.000000+00:00"}
    assert query["labels"] == {"app": "dcs"}
    assert int(query["maximumBytesBilled"]) == Limits().max_scan_bytes


def test_a_key_its_rows_repeat(google: Google) -> None:
    google.add(google.held["shop", "orders"], [order(3)])
    first = read(google, cursor="updated_at")
    assert (len(first.records), first.logs) == (8, [("declared_key_repeats", None)])
    assert first.state is not None
    assert (first.state.key, first.state.cursor) == ((), None)
    assert read(google, state=first.state, cursor="updated_at").records == []  # and it has not changed since
    assert reason(google, key=("id",)) == "key_not_unique"  # the owner's word: they are told


@pytest.mark.parametrize(
    "choice", [{"key": ("gone",)}, {"key": ("lines",)}, {"cursor": "gone"}, {"cursor": "lines"}]
)
def test_a_choice_the_table_cannot_keep(google: Google, choice: dict[str, Any]) -> None:
    assert reason(google, **choice) == "invalid_settings"


def test_a_table_of_more_rows_than_a_sync_reads(google: Google) -> None:
    def small() -> BigQuery:
        return connector(google, max_rows=3)

    first = read(google, cursor="updated_at", by=small())
    assert [r["id"] for r in first.records] == [1, 2, 3, 4]  # one more tells that there are more
    assert first.logs == [("row_guard_reached", 4)]
    google.run(google.held["shop", "orders"], "DELETE FROM {t} WHERE id = 2")  # it goes on after a change
    second = read(google, state=first.state, cursor="updated_at", by=small())
    assert [r["id"] for r in second.records] == [5, 6, 7]
    assert second.state is not None
    assert (second.state.mode, second.state.cursor) == (None, "2026-03-01T07:00:00+00:00")


def test_a_large_table_without_a_key(google: Google) -> None:
    google.put("shop", "log", [of("x", "INTEGER")], [{"x": n} for n in range(5)])
    assert len(read(google, "shop.log").records) == 5
    google.page = 2
    assert len(read(google, "shop.log").records) == 5
    assert reason(google, "shop.log", by=connector(google, max_rows=4)) == "table_too_large"
    assert not [p for _, p in google.calls if p.endswith("/data")]


def test_a_table_that_grows_past_the_guard_while_read(
    google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = google.held["shop", "orders"]
    google.held["shop", "orders"].extra["numRows"] = "2"  # what is streaming in is not counted
    first = read(google, by=connector(google, max_rows=3, page_rows=3))
    assert first.state is not None
    assert (len(first.records), first.state.mode, first.state.position) == (3, "snapshot", (None,))
    del table.extra["numRows"]
    again = read(google, state=first.state, by=connector(google, max_rows=3, page_rows=3))
    assert [r["id"] for r in again.records] == [1, 2, 3]  # from its first row, by a query now
    assert asked(google) == 1


def test_a_view_is_read_by_queries_alone(google: Google) -> None:
    google.put("shop", "recent", ORDERS[:3], [order(n) for n in (3, 1, 2)], type="VIEW")
    assert len(read(google, "shop.recent").records) == 3
    assert (asked(google), "LIMIT 10000001" in google.queries[0]["query"]) == (1, True)
    keyed = read(google, "shop.recent", key=("id",), cursor="updated_at")
    assert [r["id"] for r in keyed.records] == [1, 2, 3]
    assert keyed.state is not None
    assert keyed.state.mark is None


@pytest.mark.parametrize(
    "extra",
    [
        {"timePartitioning": {"type": "DAY", "field": "updated_at"}},
        {"timePartitioning": {"type": "DAY"}},
        {"rangePartitioning": {"field": "id"}},
    ],
)
def test_a_table_that_wants_its_partitions_named(google: Google, extra: dict[str, Any]) -> None:
    table = google.held["shop", "orders"]
    table.extra |= {"requirePartitionFilter": True, **extra}
    if "field" not in next(iter(extra.values())):  # BigQuery gives such a table a column nobody lists
        google.run(table, "ALTER TABLE {t} ADD COLUMN _PARTITIONTIME")
        kept = google._data
        google._data = lambda t, args: kept(t, args)  # type: ignore[method-assign]
        google.run(table, "UPDATE {t} SET _PARTITIONTIME = NULL")
    first = read(google, cursor="updated_at", by=connector(google, max_rows=3))
    assert [r["id"] for r in first.records] == [1, 2, 3, 4]
    assert "IS NULL" in google.queries[-1]["query"]  # rows of no partition are read too


# ------------------------------------------------------------------------------------------------------- what it costs
GIB = 1024**3


def test_the_budget_is_for_a_whole_sync(google: Google) -> None:
    for name in ("a", "b"):
        google.put("shop", name, ORDERS, [order(1)], extra=dict(KEYED), size=GIB)
    there = found(google)
    google.queries.clear()
    source = connector(google, max_scan_bytes=3 * GIB)
    chosen = [StreamSelection(there[t].name) for t in ("shop.a", "shop.b")]
    list(source.read(SIGNED_IN, chosen, {}))
    assert [int(q["maximumBytesBilled"]) // GIB for q in google.queries] == [3, 2]
    assert source.scanned == 2 * GIB


def test_the_least_a_query_costs_and_the_cache(google: Google) -> None:
    source = connector(google)
    read(google, by=source)
    assert source.scanned == 10 * 1024**2
    google.cached = True
    read(google, by=source)
    assert source.scanned == 10 * 1024**2


def test_changes_that_cost_too_much_are_read_as_the_table_lies(google: Google) -> None:
    table = google.held["shop", "orders"]
    first = read(google, cursor="updated_at")
    google.add(table, [order(8)])
    table.size = 20 * GIB
    source = connector(google)
    ask = source.ask

    def cheap_key(cfg: ResolvedConfig, method: str, path: str, **kw: Any) -> dict[str, Any]:
        """The key's check alone is within the budget."""
        table.size = 1 if "GROUP BY" in (kw.get("json") or {}).get("query", "") else 20 * GIB
        return ask(cfg, method, path, **kw)

    source.ask = cheap_key  # type: ignore[method-assign]
    again = read(google, state=first.state, cursor="updated_at", by=source)
    assert (len(again.records), again.logs) == (8, [("changes_cost_too_much", None)])
    assert again.state is not None
    assert again.state.cursor is None  # the highest value cost too much too: whole again next time
    assert reason(google, cursor="updated_at") == "cost_limit"  # nor may its key be looked at


def test_nothing_is_asked_once_the_budget_is_spent(google: Google) -> None:
    source = connector(google, max_scan_bytes=GIB)
    source.scanned = GIB - 1
    assert reason(google, by=source) == "cost_limit"
    assert asked(google) == 0


def test_a_query_that_takes_its_time(google: Google, monkeypatch: pytest.MonkeyPatch) -> None:
    google.pending = 2
    assert len(read(google, cursor="updated_at").records) == 7
    clock = iter(range(0, 10_000, 200))
    monkeypatch.setattr(client_module.time, "monotonic", lambda: float(next(clock)))
    google.pending = 9
    source = connector(google)
    assert reason(google, by=source) == "timed_out"
    assert source.scanned == Limits().max_scan_bytes  # it may still be charged for: no other is asked


# --------------------------------------------------------------------------------------------------------- tables a day
@pytest.fixture
def events(google: Google) -> dict[int, Held]:
    fields = [
        of("name", "STRING"),
        of(
            "params",
            "RECORD",
            "REPEATED",
            [of("key", "STRING"), of("value", "RECORD", fields=[of("n", "INTEGER")])],
        ),
    ]
    held = {}
    for day in range(17, 23):
        rows = [{"name": f"e{day}-{n}", "params": [{"key": "p", "value": {"n": n}}]} for n in range(3)]
        held[day] = google.put("ga4", f"events_202612{day}", fields, rows)
    return held


def names(got: Read) -> list[str]:
    return [r["name"] for r in got.records]


def test_a_table_a_day_is_one_stream(google: Google, events: dict[int, Held]) -> None:
    first = read(google, "ga4.events_*")
    assert len(first.records) == 18
    assert first.records[4] == {
        "_day": "2026-12-18",
        "_day_row": 1,
        "name": "e18-1",
        "params": [
            {
                "_key": '["2026-12-18", 1]/params/1',
                "_parent_key": '["2026-12-18", 1]',
                "key": "p",
                "value": {"n": 1},
            }
        ],
    }
    assert first.state is not None
    assert first.state.cursor == "2026-12-22"
    assert asked(google) == 0  # nothing of it is charged for


def test_days_are_read_again_until_they_settle(google: Google, events: dict[int, Held]) -> None:
    first = read(google, "ga4.events_*")
    google.add(events[19], [{"name": "late"}])
    google.add(events[18], [{"name": "never"}])  # Google never does this
    google.put(
        "ga4",
        "events_20261223",
        [of("name", "STRING"), of("extra", "BOOLEAN")],
        [{"name": "new", "extra": True}],
    )
    again = read(google, "ga4.events_*", first.state)
    assert {r["_day"] for r in again.records} == {f"2026-12-{d}" for d in (19, 20, 21, 22, 23)}
    assert "late" in names(again)
    assert again.records[-1] == {"_day": "2026-12-23", "_day_row": 0, "name": "new", "extra": True}
    assert again.state is not None
    assert (again.state.cursor, again.state.boundary) == ("2026-12-23", frozenset())
    much_later = connector(google)
    much_later.clock = lambda: NOW + timedelta(days=90)
    assert len(read(google, "ga4.events_*", again.state, by=much_later).records) == 10  # never whole again


def test_days_go_on_across_syncs(google: Google, events: dict[int, Held]) -> None:
    got: list[str] = []
    state = None
    for _ in range(4):
        one = read(google, "ga4.events_*", state, by=connector(google, max_rows=5, page_rows=2))
        got += names(one)
        state = one.state
        if state is None or state.mode is None:
            break
    assert got == [f"e{day}-{n}" for day in range(17, 23) for n in range(3)]
    changed = read(google, "ga4.events_*", state, by=connector(google, max_rows=5, page_rows=2))
    assert changed.state is not None
    assert (changed.state.mode, changed.state.position) == ("increment", ("2026-12-20", "2026-12-20", 2))
    rest = read(google, "ga4.events_*", changed.state, by=connector(google, page_rows=2))
    assert names(changed) + names(rest) == got[6:]


# ------------------------------------------------------------------------------------------------------------- values
def test_every_type(google: Google) -> None:
    fields = [
        of("i", "INTEGER"), of("f", "FLOAT"), of("n", "NUMERIC"), of("b", "BOOLEAN"), of("s", "STRING"),
        of("y", "BYTES"), of("d", "DATE"), of("dt", "DATETIME"), of("ts", "TIMESTAMP"), of("t", "TIME"),
        of("j", "JSON"), of("g", "GEOGRAPHY"), of("a", "INTEGER", "REPEATED"), of("nothing", "STRING"),
    ]  # fmt: skip
    row = {
        "i": 2**62, "f": 0.1, "n": Decimal("1.25"), "b": False, "s": "é", "y": b"\x01\xff", "d": date(2026, 3, 1),
        "dt": datetime(2026, 3, 1, 9, 30), "ts": datetime(2026, 3, 1, 9, 30, 0, 5, tzinfo=UTC),  # noqa: DTZ001
        "t": "09:30:00", "j": '{"a": 1}', "g": "POINT(1 2)", "a": [1, 2],
    }  # fmt: skip
    google.put("shop", "all", fields, [row])
    record = read(google, "shop.all").records[0]
    assert record == {
        "i": 2**62, "f": "0.1", "n": "1.25", "b": False, "s": "é", "y": "\\x01ff", "d": "2026-03-01",
        "dt": "2026-03-01T09:30:00", "ts": "2026-03-01T09:30:00.000005+00:00", "t": "09:30:00", "j": '{"a": 1}',
        "g": "POINT(1 2)", "a": [1, 2], "nothing": None,
    }  # fmt: skip


def test_a_value_too_large_for_dcs(google: Google) -> None:
    google.put("shop", "big", [of("s", "STRING")], [{"s": "x" * 50}, {"s": "y"}])
    got = read(google, "shop.big", by=connector(google, max_value_bytes=20))
    assert ([r["s"] for r in got.records], got.logs) == ([None, "y"], [("value_too_large", 1)])


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("STRING", "a'b`c"), ("BOOLEAN", True), ("BYTES", b"\x00z"), ("DATE", date(2026, 1, 2)), ("FLOAT", 1.5),
        ("NUMERIC", Decimal("2.50")), ("DATETIME", datetime(2026, 1, 2, 3)), ("TIMESTAMP", MARCH),  # noqa: DTZ001
    ],
)  # fmt: skip
def test_a_key_of_any_type_goes_on(google: Google, kind: str, value: Any) -> None:
    """The last row's key goes back into the next query as a parameter of its own type."""
    google.put("shop", "k", [of("k", kind, "REQUIRED"), of("n", "INTEGER", "REQUIRED")],
               [{"k": value, "n": n} for n in range(1, 6)])  # fmt: skip
    seen: list[int] = []
    state = None
    for _ in range(3):
        got = read(google, "shop.k", state, key=("k", "n"), by=connector(google, max_rows=2))
        seen += [r["n"] for r in got.records]
        state = got.state
    assert seen == [1, 2, 3, 4, 5]


def test_a_table_gone_since_it_was_chosen(google: Google) -> None:
    source = connector(google)
    with pytest.raises(ConnectorError, match="not_found"):
        list(source.read(SIGNED_IN, [StreamSelection("shop_gone_00000000")], {}))
