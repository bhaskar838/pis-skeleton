"""The Snowflake connector against a stand-in for its SQL API (``snowflake_api``)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from decimal import Decimal
from typing import Any

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from snowflake_api import DATABASE, USER, Col, Held, RefusedError, Warehouse, number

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
from dcs_connector_snowflake import Snowflake
from dcs_connector_snowflake import client as client_module
from dcs_connector_snowflake.client import named
from dcs_connector_snowflake.values import Field, cell

NOW = datetime(2026, 12, 24, 20, tzinfo=UTC)
MARCH = datetime(2026, 3, 1, tzinfo=UTC)
ORDERS = [
    number("ID", nullable=False),
    number("TOTAL", 2),
    Col("UPDATED_AT", "TIMESTAMP_TZ"),
    Col("LINES", "VARIANT"),
]


def order(n: int, at: datetime | None = None) -> dict[str, Any]:
    moved = at or MARCH + timedelta(hours=n)
    return {"ID": n, "TOTAL": Decimal(n) / 4, "UPDATED_AT": moved, "LINES": [{"sku": f"s{n}", "qty": n}]}


def a_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem, plain = serialization.Encoding.PEM, serialization.NoEncryption()
    private = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, plain)
    public = key.public_key().public_bytes(pem, serialization.PublicFormat.SubjectPublicKeyInfo)
    return private.decode(), public.decode()


@pytest.fixture(scope="module")
def key_pair() -> tuple[str, str]:
    return a_pair()


@pytest.fixture
def snow(key_pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[Warehouse]:
    monkeypatch.setattr(client_module, "FIRST_WAIT_S", 0.0)
    api = Warehouse(key_pair[1])
    api.put("SHOP", "ORDERS", ORDERS, [order(n) for n in range(1, 8)], key=("ID",))
    yield api
    api.gone()


@pytest.fixture
def cfg(key_pair: tuple[str, str]) -> ResolvedConfig:
    settings = {"account": "ACME-ANALYTICS", "database": "shopdb", "user": USER}
    return ResolvedConfig(settings, "generated_key_pair", {"private_key": key_pair[0]})


def connector(snow: Warehouse, **limits: Any) -> Snowflake:
    return Snowflake(snow.session(), clock=lambda: NOW, limits=Limits(**limits))


def found(snow: Warehouse, cfg: ResolvedConfig) -> dict[str, StreamDescriptor]:
    return {t.title: t for t in connector(snow).discover(cfg)}


class Read:
    def __init__(self, events: Any) -> None:
        self.records: list[dict[str, Any]] = []
        self.logs: list[tuple[str, int | None]] = []
        self.pages = 0
        self.state: StreamState | None = None
        for event in events:
            if isinstance(event, RecordBatch):
                self.pages += 1
                self.records += [dict(r) for r in event.records]
            elif isinstance(event, LogEvent):
                self.logs.append((event.code, event.count))
            elif isinstance(event, StateCheckpoint):
                self.state = StreamState.from_json(json.loads(json.dumps(event.state.to_json())))


@pytest.fixture
def read(snow: Warehouse, cfg: ResolvedConfig) -> Any:
    def one(
        title: str = "SHOP.ORDERS", state: StreamState | None = None, *, by: Any = None, **choice: Any
    ) -> Read:
        """One sync of one table, as its owner chose."""
        name = found(snow, cfg)[title].name
        snow.statements.clear()
        source = by or connector(snow)
        return Read(source.read(cfg, [StreamSelection(name, **choice)], {name: state} if state else {}))

    return one


def reason(call: Any, *args: Any, **kwargs: Any) -> str:
    with pytest.raises(ConnectorError) as raised:
        call(*args, **kwargs)
    return raised.value.reason


def asked_of(snow: Warehouse, table: str) -> list[str]:
    return [b["statement"] for b in snow.statements if f'"{table}" AS "t"' in b["statement"]]


# ------------------------------------------------------------------------------------------------------ the contract
def test_it_keeps_the_contract(snow: Warehouse, cfg: ResolvedConfig) -> None:
    table = snow.held["SHOP", "ORDERS"]
    snow.put("SHOP", "NOTES", [Col("TEXT", "TEXT")], [{"TEXT": "a"}, {"TEXT": None}])

    def touch(n: int) -> None:
        for i in range(1, n + 1):
            moved = MARCH + timedelta(days=30, minutes=i)
            text = moved.strftime("%Y-%m-%dT%H:%M:%S.000000000+00:00")
            snow.run(table, 'UPDATE {t} SET "UPDATED_AT" = ? WHERE "ID" = ?', text, i)

    stream = found(snow, cfg)["SHOP.ORDERS"].name
    fixture = Fixture(
        cfg=cfg, reach=snow.session(), stream=stream, cursor="UPDATED_AT", touch=touch,
        owner=cfg, wrote=snow.other_than_reading,
    )  # fmt: skip
    assert contract_test.run(Snowflake, fixture, now=NOW) == []


# -------------------------------------------------------------------------------------------------------- signing in
@pytest.mark.parametrize(
    "typed",
    [
        "acme-analytics",
        "ACME-Analytics",
        "ACME-ANALYTICS.snowflakecomputing.com",
        "https://acme-analytics.snowflakecomputing.com/",
    ],
)
def test_an_account_however_its_owner_names_it(snow: Warehouse, cfg: ResolvedConfig, typed: str) -> None:
    assert connector(snow).check(replace(cfg, settings={**cfg.settings, "account": typed})).ok


@pytest.mark.parametrize(
    ("typed", "address"),
    [
        ("xy12345.ap-south-1.aws", "https://xy12345.ap-south-1.aws.snowflakecomputing.com"),
        ("ACME-MY_ACCOUNT", "https://acme-my-account.snowflakecomputing.com"),
        ("evil.example", "https://evil.example.snowflakecomputing.com"),  # never anybody else's
    ],
)
def test_where_an_account_is(cfg: ResolvedConfig, typed: str, address: str) -> None:
    spec = Snowflake(requests.Session()).spec()
    there = replace(cfg, settings={**cfg.settings, "account": typed})
    assert Snowflake.base_for(spec, there) == address
    simulated = replace(there, base_url="http://vendor-sim:8090/api/snowflake")
    assert Snowflake.base_for(spec, simulated) == "http://vendor-sim:8090/api/snowflake"


@pytest.mark.parametrize("typed", ["", "a..b", "-acme", "acme/path", "acme@evil.example", "a:443", "a b"])
def test_what_is_no_account(cfg: ResolvedConfig, typed: str) -> None:
    spec = Snowflake(requests.Session()).spec()
    with pytest.raises(ConnectorError, match="invalid_settings"):
        Snowflake.base_for(spec, replace(cfg, settings={**cfg.settings, "account": typed}))


def test_a_locators_region_is_no_part_of_its_name(cfg: ResolvedConfig) -> None:
    from joserfc import jws

    there = replace(cfg, settings={**cfg.settings, "account": "xy12345.ap-south-1.aws"})
    token = Snowflake(requests.Session()).headers(there)["Authorization"].removeprefix("Bearer ")
    claims = json.loads(jws.extract_compact(token.encode()).payload)
    assert claims["sub"] == f"XY12345.{USER}"
    assert claims["iss"].startswith(f"XY12345.{USER}.SHA256:")


def test_a_token_is_signed_again_before_it_is_a_minute_old(snow: Warehouse, cfg: ResolvedConfig) -> None:
    source = connector(snow)
    first = source.headers(cfg)
    assert source.headers(cfg) == first
    assert source._token is not None
    source._token = (source._token[0], time.time() - 40)
    assert source.headers(cfg) != {**first, "Authorization": f"Bearer {source._token[0]}x"}
    assert time.time() - source._token[1] < 5


def test_a_key_snowflake_was_not_given(snow: Warehouse, cfg: ResolvedConfig) -> None:
    other = replace(cfg, credentials={"private_key": a_pair()[0]})
    assert connector(snow).check(other).reason == "unauthorized"
    assert (
        connector(snow).check(replace(cfg, credentials={"private_key": "no key"})).reason
        == "invalid_settings"
    )
    assert connector(snow).check(replace(cfg, credentials={})).reason == "invalid_settings"


@pytest.mark.parametrize(
    ("status", "code", "state", "said"),
    [
        (422, "000606", "57P03", "forbidden"),
        (422, "999999", "57P03", "forbidden"),
        (422, "003001", "42501", "forbidden"),
        (422, "002003", "42S02", "not_found"),
        (422, "002043", "02000", "not_found"),
        (422, "090073", "22000", "cost_limit"),
        (422, "000630", "57014", "timed_out"),
        (408, "", "", "timed_out"),
        (403, "", "", "forbidden"),
        (404, "", "", "not_found"),
        (429, "", "", "rate_limited"),
        (422, "001003", "42000", "vendor_error"),
        (503, "", "", "vendor_error"),
    ],
)
def test_what_snowflake_refuses_with(
    snow: Warehouse, cfg: ResolvedConfig, status: int, code: str, state: str, said: str
) -> None:
    snow.refuse = lambda method, text: RefusedError(status, code, state)
    assert connector(snow).check(cfg).reason == said


def test_an_answer_without_a_reason(cfg: ResolvedConfig, snow: Warehouse) -> None:
    response = requests.Response()
    response.status_code, response._content = 502, b"<html>"
    assert connector(snow).answered(response) == "vendor_error"
    response._content = b"[]"
    assert connector(snow).answered(response) == "vendor_error"


def test_a_database_or_a_warehouse_that_is_not_there(snow: Warehouse, cfg: ResolvedConfig) -> None:
    for wrong in ({"database": "elsewhere"}, {"warehouse": "elsewhere"}):
        assert connector(snow).check(replace(cfg, settings={**cfg.settings, **wrong})).reason == "not_found"
    assert connector(snow).check(replace(cfg, settings={**cfg.settings, "warehouse": "dcs_reader"})).ok


def test_a_database_nobody_shared_a_table_of(key_pair: tuple[str, str], cfg: ResolvedConfig) -> None:
    empty = Warehouse(key_pair[1])
    assert connector(empty).check(cfg).reason == "not_found"
    assert connector(empty).discover(cfg) == []


def test_nobody_answers(key_pair: tuple[str, str], cfg: ResolvedConfig) -> None:
    class Slow(Warehouse):
        def send(self, *args: Any, **kwargs: Any) -> requests.Response:
            raise requests.ReadTimeout

    assert connector(Slow(key_pair[1])).check(cfg).reason == "timed_out"


@pytest.mark.parametrize(
    ("typed", "exact"),
    [
        ("sales", "SALES"),
        (" sales_2026$ ", "SALES_2026$"),
        ("SALES", "SALES"),
        ("Sales", "Sales"),
        ("sales data", "sales data"),
        ('"sales"', "sales"),
        ('"a ""b"""', 'a "b"'),
    ],
)
def test_a_name_as_snowflake_keeps_it(typed: str, exact: str) -> None:
    assert named(typed) == exact


# ------------------------------------------------------------------------------------------------- a statement's life
def test_a_statement_is_asked_after_until_it_is_done(snow: Warehouse, cfg: ResolvedConfig) -> None:
    snow.pending = 3
    assert connector(snow).check(cfg).ok
    assert [method for method, _ in snow.calls] == ["POST", "GET", "GET", "GET", "GET"]
    assert snow.cancelled == []


def test_a_statement_done_at_once(snow: Warehouse, cfg: ResolvedConfig) -> None:
    snow.at_once = True
    assert connector(snow).check(cfg).ok
    assert [method for method, _ in snow.calls] == ["POST"]


def test_a_statement_that_takes_too_long_is_ended(
    snow: Warehouse, cfg: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    snow.pending = 1_000_000
    monkeypatch.setattr(client_module, "GRACE_S", -300)  # so late already
    assert connector(snow).check(cfg).reason == "timed_out"
    assert len(snow.cancelled) == 1


def test_a_sync_that_is_stopped_leaves_nothing_running(
    snow: Warehouse, cfg: ResolvedConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    class StoppedError(BaseException):
        """As the worker stops the thread that reads."""

    def stop(_: float) -> None:
        raise StoppedError

    snow.pending = 1_000_000
    monkeypatch.setattr(client_module.time, "sleep", stop)
    with pytest.raises(StoppedError):
        connector(snow).check(cfg)
    assert len(snow.cancelled) == 1


def test_a_statement_that_failed_is_not_ended_again(snow: Warehouse, cfg: ResolvedConfig) -> None:
    snow.refuse = lambda method, text: RefusedError(422, "000630", "57014") if method == "GET" else None
    assert connector(snow).check(cfg).reason == "timed_out"
    assert snow.cancelled == []
    snow.refuse = lambda method, text: RefusedError(503) if method == "GET" else None  # still running, maybe
    assert connector(snow).check(cfg).reason == "vendor_error"
    assert len(snow.cancelled) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"unexpected": True},
        {"data": [["a", "b"]], "resultSetMetaData": {"numRows": 1, "rowType": [{"name": "A"}]}},
        {"data": [], "resultSetMetaData": {"numRows": "many", "rowType": []}},
    ],
)
def test_an_answer_that_is_not_what_is_documented(
    snow: Warehouse, cfg: ResolvedConfig, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
) -> None:
    monkeypatch.setattr(snow, "_results", lambda handle, part: (200, answer))
    assert connector(snow).check(cfg).reason == "vendor_error"
    monkeypatch.setattr(snow, "_submit", lambda body: (202, {}))
    assert connector(snow).check(cfg).reason == "vendor_error"


# ------------------------------------------------------------------------------------------------------ what is there
def test_what_a_database_holds(snow: Warehouse, cfg: ResolvedConfig) -> None:
    snow.put(
        "SHOP",
        "LINES",
        [number("ORDER_ID"), number("NO"), Col("_FIVETRAN_SYNCED", "TIMESTAMP_LTZ"), Col("PRICE", "FLOAT")],
        [{"ORDER_ID": 1, "NO": 1}],
        key=("ORDER_ID", "NO"),
    )
    snow.put("PUBLIC", "RECENT", [number("ID"), Col("DAY", "DATE"), Col("AT", "TIME")], type="VIEW")
    snow.put("PUBLIC", "SCRATCH", [number("ID")], type="TEMPORARY TABLE")
    link = {
        "pk_schema_name": "SHOP",
        "pk_table_name": "ORDERS",
        "pk_column_name": "ID",
        "fk_schema_name": "SHOP",
    }
    link |= {"fk_table_name": "LINES", "fk_column_name": "ORDER_ID", "key_sequence": "1", "fk_name": "FK"}
    snow.links.append(link)
    there = found(snow, cfg)
    assert list(there) == ["PUBLIC.RECENT", "SHOP.LINES", "SHOP.ORDERS"]
    recent, lines, orders = there.values()
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("ID",),
        ("UPDATED_AT",),
        7,
    )
    assert [(c.name, c.declared, c.nullable, c.cursor) for c in orders.columns] == [
        ("ID", "NUMBER(38,0)", False, "integer"),
        ("TOTAL", "NUMBER(38,2)", True, "number"),
        ("UPDATED_AT", "TIMESTAMP_TZ", True, "datetime"),
        ("LINES", "VARIANT", True, None),
    ]
    assert (lines.primary_key, lines.cursor_candidates) == (("ORDER_ID", "NO"), ("_FIVETRAN_SYNCED",))
    assert [c.cursor for c in lines.columns] == ["integer", "integer", "datetime", "number"]
    [key] = lines.foreign_keys
    assert (key.columns, key.referred_table, key.referred_columns) == (("ORDER_ID",), "ORDERS", ("ID",))
    assert (recent.kind, recent.estimated_rows, recent.supports_incremental) == ("view", None, False)
    assert [c.cursor for c in recent.columns] == ["integer", "datetime", None]


def test_a_look_without_the_links(snow: Warehouse, cfg: ResolvedConfig) -> None:
    snow.refuse = lambda method, text: RefusedError(422, "003001", "42501") if "IMPORTED" in text else None
    assert found(snow, cfg)["SHOP.ORDERS"].foreign_keys == ()
    snow.refuse = lambda method, text: RefusedError(422, "003001", "42501") if "PRIMARY" in text else None
    assert reason(connector(snow).discover, cfg) == "forbidden"


# ------------------------------------------------------------------------------------------------------------ reading
def test_every_value_is_kept(snow: Warehouse, cfg: ResolvedConfig, read: Any) -> None:
    columns = [
        number("N"), number("D", 3), Col("F", "FLOAT"), Col("B", "BOOLEAN"), Col("T", "TEXT"), Col("X", "BINARY"),
        Col("DAY", "DATE"), Col("AT", "TIME"), Col("PLAIN", "TIMESTAMP_NTZ"), Col("LOCAL", "TIMESTAMP_LTZ"),
        Col("ZONED", "TIMESTAMP_TZ"), Col("LIST", "ARRAY"), Col("PLACE", "GEOGRAPHY"),
    ]  # fmt: skip
    row = {
        "N": 12345678901234567, "D": Decimal("1.5"), "F": 0.1, "B": True, "T": "ünïcode ' ?", "X": b"\x01\xff",
        "DAY": date(2026, 3, 1), "AT": clock_time(9, 30, 0, 250_000),
        "PLAIN": datetime(2026, 3, 1, 9, 30),  # noqa: DTZ001
        "LOCAL": MARCH, "ZONED": "2026-03-01T09:30:00.123456789+05:30",
        "LIST": [1, {"a": None}], "PLACE": '{"type":"Point"}',
    }  # fmt: skip
    snow.put("SHOP", "KINDS", columns, [row, {}])
    first, second = read("SHOP.KINDS").records
    assert first == {
        "N": 12345678901234567, "D": "1.500", "F": "0.1", "B": True, "T": "ünïcode ' ?", "X": "\\x01ff",
        "DAY": "2026-03-01", "AT": "09:30:00.250000", "PLAIN": "2026-03-01T09:30:00",
        "LOCAL": "2026-03-01T00:00:00+00:00", "ZONED": "2026-03-01T09:30:00.123456+05:30",
        "LIST": '[1, {"a": null}]', "PLACE": '{"type":"Point"}',
    }  # fmt: skip
    assert set(second.values()) == {None}


def test_values_dcs_cannot_hold(snow: Warehouse, cfg: ResolvedConfig, read: Any) -> None:
    snow.put("SHOP", "BIG", [Col("T", "TEXT"), Col("X", "BINARY")], [{"T": "x" * 200, "X": b"x" * 200}])
    kept = read("SHOP.BIG", by=connector(snow, max_value_bytes=100))
    assert (kept.records, kept.logs) == ([{"T": None, "X": None}], [("value_too_large", 2)])
    late = "12026-03-01T00:00:00.000000000"
    assert cell(Field("AT", "TIMESTAMP_NTZ"), late, 100, {}) == late


def test_a_table_is_read_by_one_statement_in_no_order(snow: Warehouse, read: Any) -> None:
    snow.part = 3
    whole = read(cursor="UPDATED_AT", by=connector(snow, page_rows=2))
    assert [r["ID"] for r in whole.records] == [1, 2, 3, 4, 5, 6, 7]
    assert whole.pages == 5  # no larger than asked for, whatever Snowflake's parts hold
    said = asked_of(snow, "ORDERS")
    assert len(said) == 3  # whether its key is one, its cursor's highest value, its rows
    assert "ORDER BY" not in said[-1]
    assert whole.state is not None
    assert (whole.state.cursor, whole.state.mode) == ("2026-03-01T07:00:00+00:00", None)


def test_a_table_that_has_not_changed_is_left_alone(snow: Warehouse, read: Any) -> None:
    first = read(cursor="UPDATED_AT")
    again = read(cursor="UPDATED_AT", state=first.state)
    assert (again.records, asked_of(snow, "ORDERS")) == ([], [])
    snow.run(snow.held["SHOP", "ORDERS"], 'DELETE FROM {t} WHERE "ID" = 1')
    read(cursor="UPDATED_AT", state=again.state)
    assert len(asked_of(snow, "ORDERS")) == 1


@pytest.mark.parametrize("about", [{"IS_DYNAMIC": "YES"}, {"IS_HYBRID": "YES"}, {"IS_ICEBERG": "YES"}])
def test_a_table_that_changes_without_a_word_is_always_asked(
    snow: Warehouse, read: Any, about: dict[str, str]
) -> None:
    snow.held["SHOP", "ORDERS"].about = about
    first = read(cursor="UPDATED_AT")
    read(cursor="UPDATED_AT", state=first.state)
    assert len(asked_of(snow, "ORDERS")) == 1


def test_changes_are_read_in_the_cursors_order(snow: Warehouse, read: Any) -> None:
    first = read(cursor="UPDATED_AT")
    moved = "2026-03-02T10:00:00.123456789+05:30"
    snow.run(snow.held["SHOP", "ORDERS"], 'UPDATE {t} SET "UPDATED_AT" = ? WHERE "ID" = 2', moved)
    more = read(cursor="UPDATED_AT", state=first.state)
    assert [r["ID"] for r in more.records] == [7, 2]  # and those at the cursor, once more
    [said] = asked_of(snow, "ORDERS")
    assert 'ORDER BY "t"."UPDATED_AT" ASC, "t"."ID" ASC' in said
    [bound] = snow.statements[-1]["bindings"].values()
    assert bound["value"] == "2026-03-01T06:55:00.000000000+00:00"  # five minutes back


def test_changes_cut_short_go_on_to_the_nanosecond(snow: Warehouse, read: Any) -> None:
    first = read(cursor="UPDATED_AT")
    for n in (1, 2, 3, 4):  # within one microsecond
        moved = f"2026-03-02T10:00:00.12345600{n}+00:00"
        snow.run(snow.held["SHOP", "ORDERS"], 'UPDATE {t} SET "UPDATED_AT" = ? WHERE "ID" = ?', moved, n)
    state, seen = first.state, []
    for _ in range(4):
        by = connector(snow, max_rows=2, page_rows=2, lookback=timedelta(0))
        some = read(cursor="UPDATED_AT", state=state, by=by)
        state = some.state
        seen += [r["ID"] for r in some.records]
    assert seen == [7, 1, 2, 3, 4]


def test_a_large_table_is_read_over_several_syncs(snow: Warehouse, read: Any) -> None:
    state, seen, syncs = None, [], 0
    while state is None or state.mode is not None:
        some = read(state=state, by=connector(snow, max_rows=3, page_rows=2))
        state = some.state
        seen += [r["ID"] for r in some.records]
        syncs += 1
    assert (seen, syncs) == ([1, 2, 3, 4, 5, 6, 7], 2)


def test_a_table_that_grew_while_it_was_read(snow: Warehouse, read: Any) -> None:
    """Snowflake's own count said a sync could read it whole; the next one goes about it in order."""
    by = connector(snow, max_rows=3)
    snow.run(snow.held["SHOP", "ORDERS"], 'DELETE FROM {t} WHERE "ID" > 3')
    describe = snow._describe

    def grown() -> None:
        describe()
        if len(asked_of(snow, "ORDERS")) == 1:
            snow.db.execute('INSERT INTO "SHOP"."ORDERS" SELECT "ID" + 3, 0, NULL, NULL FROM "SHOP"."ORDERS"')

    snow._describe = grown  # type: ignore[method-assign]
    cut = read(by=by)
    snow._describe = describe  # type: ignore[method-assign]
    assert cut.logs == [("row_guard_reached", 4)]
    assert cut.state is not None
    rest = read(state=cut.state, by=connector(snow, max_rows=30))
    assert [r["ID"] for r in rest.records] == [1, 2, 3, 4, 5, 6]


def test_a_view_has_no_size_and_is_read_in_order(snow: Warehouse, read: Any) -> None:
    snow.put("SHOP", "OPEN", ORDERS, [order(n) for n in (3, 1, 2)], type="VIEW")
    assert reason(read, "SHOP.OPEN", key=("NOBODY",)) == "invalid_settings"
    chosen = read("SHOP.OPEN", key=("ID",))
    assert [r["ID"] for r in chosen.records] == [1, 2, 3]
    assert chosen.state is not None
    assert chosen.state.mark is None


def test_a_table_without_a_key(snow: Warehouse, read: Any) -> None:
    snow.put("SHOP", "NOTES", [Col("TEXT", "TEXT")], [{"TEXT": "a"}, {"TEXT": "a"}, {"TEXT": "b"}])
    assert [r["TEXT"] for r in read("SHOP.NOTES").records] == ["a", "a", "b"]
    assert reason(read, "SHOP.NOTES", by=connector(snow, max_rows=2)) == "table_too_large"
    assert asked_of(snow, "NOTES") == []  # its size is known without reading a row
    snow.held["SHOP", "NOTES"].type = "VIEW"
    assert reason(read, "SHOP.NOTES", by=connector(snow, max_rows=2)) == "table_too_large"


def test_a_declared_key_that_repeats(snow: Warehouse, read: Any) -> None:
    snow.put("SHOP", "TWICE", [number("ID")], [{"ID": 1}, {"ID": 1}], key=("ID",))
    kept = read("SHOP.TWICE")
    assert (kept.records, kept.logs) == ([{"ID": 1}, {"ID": 1}], [("declared_key_repeats", None)])
    assert reason(read, "SHOP.TWICE", key=("ID",)) == "key_not_unique"
    snow.held["SHOP", "TWICE"].about = {"IS_HYBRID": "YES"}  # whose key Snowflake keeps: nobody asks
    read("SHOP.TWICE")
    assert len(asked_of(snow, "TWICE")) == 1


@pytest.mark.parametrize(
    "choice", [{"key": ("LINES",)}, {"key": ("NOBODY",)}, {"cursor": "LINES"}, {"cursor": "NOBODY"}]
)
def test_a_choice_that_does_not_fit(read: Any, choice: dict[str, Any]) -> None:
    assert reason(read, **choice) == "invalid_settings"


@pytest.mark.parametrize("kind", ["TEXT", "BOOLEAN", "BINARY", "DATE", "TIME", "FLOAT", "TIMESTAMP_NTZ"])
def test_a_key_of_any_type_is_gone_on_with(snow: Warehouse, read: Any, kind: str) -> None:
    values: dict[str, list[Any]] = {
        "TEXT": ["a", "it's ?", "z"],
        "BOOLEAN": [False, True],
        "BINARY": [b"\x01", b"\x02\xff", b"\xaa"],
        "DATE": [date(2026, 3, n) for n in (1, 2, 3)],
        "TIME": [clock_time(9, n) for n in (1, 2, 3)],
        "FLOAT": [0.1, 1.5, 2e10],
        "TIMESTAMP_NTZ": [datetime(2026, 3, n, 9, 30) for n in (1, 2, 3)],  # noqa: DTZ001
    }
    snow.put("SHOP", "KEYED", [Col("K", kind)], [{"K": v} for v in values[kind]], key=("K",))
    state, seen, syncs = None, [], 0
    while state is None or state.mode is not None:
        some = read("SHOP.KEYED", state=state, by=connector(snow, max_rows=1, page_rows=1))
        state = some.state
        seen += [r["K"] for r in some.records]
        syncs += 1
        assert syncs < 9
    assert len(seen) == len(set(seen)) == len(values[kind])


def test_a_table_that_is_gone(snow: Warehouse, cfg: ResolvedConfig) -> None:
    name = found(snow, cfg)["SHOP.ORDERS"].name
    source = connector(snow)
    del snow.held["SHOP", "ORDERS"]
    assert reason(lambda: list(source.read(cfg, [StreamSelection(name)], {}))) == "not_found"


def test_what_a_sync_asks_once(snow: Warehouse, cfg: ResolvedConfig) -> None:
    snow.put("SHOP", "NOTES", [Col("TEXT", "TEXT")], [{"TEXT": "a"}])
    names = [t.name for t in found(snow, cfg).values()]
    snow.statements.clear()
    list(connector(snow).read(cfg, [StreamSelection(name) for name in names], {}))
    said = [b["statement"] for b in snow.statements]
    assert len([s for s in said if '"TABLES"' in s]) == 1
    assert len([s for s in said if s.startswith("SHOW ")]) == 1
    assert snow.statements[0]["database"] == DATABASE


def test_it_asks_only_to_read(snow: Warehouse, cfg: ResolvedConfig, read: Any) -> None:
    held: Held = snow.held["SHOP", "ORDERS"]
    read(cursor="UPDATED_AT")
    snow.run(held, 'UPDATE {t} SET "TOTAL" = 0')
    assert snow.other_than_reading() == []
