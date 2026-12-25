"""``Warehouse`` (ADR-0173): what a warehouse is asked and how, and how a table is read that says when it changed, names
a key it holds no row to and charges for what it is asked."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests.adapters import BaseAdapter
from sqlalchemy import Column, Integer, MetaData, String, Table
from sqlalchemy.engine.default import DefaultDialect

from dcs_connector_sdk.rest import ConnectorError, default_session
from dcs_connector_sdk.sql import contract_test, statements
from dcs_connector_sdk.sql.contract_test import Fixture
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.sql.reading import Chunk, Cursor, Limits, PageSize, Position, TableReader
from dcs_connector_sdk.sql.testing import SPEC, SYNC, T0
from dcs_connector_sdk.sql.values import Scalar, encode
from dcs_connector_sdk.sql.warehouse import Quoted, Rendered, Warehouse, WarehouseCompiler, render, signed
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    CheckReason,
    ColumnInfo,
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)

TOKEN = "a-long-enough-token"


# ----------------------------------------------------------------------------------------------- statements as text
class Marks(WarehouseCompiler):
    def placeholder(self, name: str, type_: Any) -> str:
        return f"CAST(@{name} AS {type_.__class__.__name__})"


class Dialect(DefaultDialect):
    statement_compiler = Marks
    preparer = Quoted
    supports_statement_cache = False


ORDERS = Table("orders", MetaData(), Column("id", Integer), Column("order", String), schema="Sales")


def test_a_statement_holds_no_value_and_quotes_every_name() -> None:
    table = ORDERS.alias("t")
    asked = render(statements.page(table, [table.c.order, table.c.id], 5, position=("it's", 4)), Dialect())
    assert asked == Rendered(
        'SELECT "t"."id", "t"."order" \nFROM "Sales"."orders" AS "t" \n'
        'WHERE "t"."order" > CAST(@p0 AS String) OR "t"."order" = CAST(@p1 AS String) AND "t"."id" > '
        'CAST(@p2 AS Integer) ORDER BY "t"."order" ASC, "t"."id" ASC\n LIMIT 5',
        tuple((n, v[1], v[2]) for n, v in zip(("p0", "p1", "p2"), asked.values, strict=True)),
    )
    assert [v[2] for v in asked.values] == ["it's", "it's", 4]


def test_a_warehouse_says_how_it_writes_a_value() -> None:
    class Plain(Dialect):
        statement_compiler = WarehouseCompiler

    with pytest.raises(NotImplementedError):
        render(statements.probe(), Plain())


# ------------------------------------------------------------------------------------------------------- signing in
def pem(key: Any, private: bool = True) -> str:
    form = serialization.Encoding.PEM
    if not private:
        spki = serialization.PublicFormat.SubjectPublicKeyInfo
        return str(key.public_key().public_bytes(form, spki).decode())
    pkcs8 = serialization.PrivateFormat.PKCS8
    return str(key.private_bytes(form, pkcs8, serialization.NoEncryption()).decode())


def test_a_key_signs_what_its_other_half_reads() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.decode(signed(pem(key), {"iss": "dcs"}), RSAKey.import_key(pem(key, private=False)))
    assert (token.header, token.claims) == ({"alg": "RS256", "typ": "JWT"}, {"iss": "dcs"})
    others = ["no key", "", pem(key, private=False), pem(ec.generate_private_key(ec.SECP256R1()))]
    for other in others:
        with pytest.raises(ConnectorError, match="invalid_settings"):
            signed(other, {"iss": "dcs"})


# ------------------------------------------------------------------------------------------------- over the network
@dataclass
class Store(BaseAdapter):
    """A warehouse with one table, of whose rows ``/rows`` gives those from ``at`` on."""

    rows: list[dict[str, Any]] = field(
        default_factory=lambda: [{"id": i, "at": (T0 + timedelta(hours=i)).isoformat()} for i in range(1, 8)]
    )
    answers: list[tuple[int, bytes]] = field(default_factory=list)  # given first
    asked: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        super().__init__()

    def close(self) -> None:
        """Nothing is open."""

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        self.asked.append(f"{request.method} {request.url}")
        response = requests.Response()
        response.request, response.url = request, str(request.url)
        status, body = 200, json.dumps({"rows": self.rows}).encode()
        if request.headers["Authorization"] != f"Bearer {TOKEN}":
            status, body = 401, b"{}"
        elif self.answers:
            status, body = self.answers.pop(0)
        response.status_code, response._content = status, body
        return response


class Shelf(Warehouse):
    id = "shelf"
    version = "1.0.0"
    BASE_URL = "https://shelf.example/api"
    SPEC_DOC = SPEC | {
        "connector": "shelf",
        "auth": [{"type": "oauth2", "provider": "google"}],
        "database": SPEC["database"] | {"transport": "https"},
    }

    def headers(self, cfg: ResolvedConfig) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials['access_token']}"}

    def answer_status(self, response: requests.Response) -> int:
        return 429 if response.content == b'{"slow": "down"}' else super().answer_status(response)

    def probe(self, cfg: ResolvedConfig) -> None:
        self.ask(cfg, "GET", "/rows")

    def find(self, cfg: ResolvedConfig) -> Discovery:
        self.probe(cfg)
        columns = (ColumnInfo("id", "INT", False, "integer"), ColumnInfo("at", "TIME", False, "datetime"))
        return Discovery(
            (
                StreamDescriptor(
                    "orders", "orders", ("id",), None, True, columns=columns, cursor_candidates=("at",)
                ),
            )
        )

    @contextmanager
    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> Iterator[Opened]:
        rows = self.ask(cfg, "GET", "/rows")["rows"]
        held = [{"id": r["id"], "at": datetime.fromisoformat(r["at"])} for r in rows]
        yield Opened(held, AT if selection.cursor else None)


CFG = ResolvedConfig({"path": "shelf"}, "oauth2", {"access_token": TOKEN})


def session(store: Store) -> requests.Session:
    made = default_session(max_attempts=3, backoff=0)
    made.mount("https://", store)
    return made


def test_a_warehouse_keeps_the_contract() -> None:
    store = Store()

    def touch(n: int) -> None:
        for row in store.rows[:n]:
            row["at"] = (T0 + timedelta(days=30)).isoformat()

    fixture = Fixture(CFG, session(store), "orders", "at", touch, owner=CFG, wrote=list)
    assert contract_test.run(Shelf, fixture, now=SYNC) == []
    fixture = replace(fixture, cfg=replace(CFG, credentials={"access_token": "of-somebody-else"}))
    assert ("check", "the check failed (unauthorized)") in {
        (f.case, f.detail) for f in contract_test.run(Shelf, fixture, now=SYNC)
    }


def test_requests_go_to_the_vendor_or_to_the_simulator() -> None:
    store = Store()
    shelf = Shelf(session(store))
    assert shelf.check(CFG).ok
    assert shelf.check(replace(CFG, base_url="https://simulator.example/api/shelf/")).ok
    assert store.asked == [
        "GET https://shelf.example/api/rows",
        "GET https://simulator.example/api/shelf/rows",
    ]


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        ([(200, b'{"slow": "down"}')] * 2, None),
        ([(200, b'{"slow": "down"}')] * 3, "rate_limited"),
        ([(403, b"{}")], "forbidden"),
        ([(200, b"[]")], "vendor_error"),
        ([(200, b"<html>")], "vendor_error"),
    ],
)
def test_an_answer_that_is_an_error(answers: list[tuple[int, bytes]], reason: CheckReason | None) -> None:
    assert Shelf(session(Store(answers=list(answers)))).check(CFG).reason == reason


def test_a_network_that_fails() -> None:
    class Broken(Store):
        failure: Exception = requests.ReadTimeout()

        def send(self, *args: Any, **kwargs: Any) -> requests.Response:
            raise self.failure

    broken = Broken()
    assert Shelf(session(broken)).check(CFG).reason == "timed_out"
    broken.failure = requests.ConnectionError()
    assert Shelf(session(broken)).check(CFG).reason == "unreachable"


def test_a_warehouse_needs_a_sign_in_and_has_no_certificate_to_look_at() -> None:
    shelf = Shelf(session(Store()))
    assert shelf.settings_errors(replace(CFG, credentials={})) == ["/credentials/access_token: required"]
    with pytest.raises(ConnectorError, match="invalid_settings"):
        shelf.server_certificate(CFG)
    with pytest.raises(NotImplementedError):
        Warehouse(session(Store())).headers(CFG)


# ----------------------------------------------------------------------------------------------- how a table is read
AT = Cursor("at", "datetime", datetime)
ONE = StreamSelection("orders", cursor="at")


@dataclass
class Opened:
    """A table of a warehouse's: ``repeats``, whether its rows share the key it names; ``dear``, what it is asked that
    costs too much."""

    rows: list[dict[str, Any]]
    cursor: Cursor | None = AT
    key: tuple[str, ...] = ("id",)
    enforced: bool = False
    mark: str | None = None
    repeats: bool = False
    dear: frozenset[str] = frozenset()
    did: list[str] = field(default_factory=list)

    def _do(self, what: str) -> None:
        self.did.append(what)
        if what in self.dear:
            raise ConnectorError("cost_limit")

    def not_a_key(self) -> bool:
        self._do("not_a_key")
        return self.repeats

    def high_water(self) -> Scalar:
        assert self.cursor is not None
        return encode(max(r[self.cursor.name] for r in self.rows))

    def _pages(self, by: Sequence[str], position: Position | None, size: PageSize) -> Iterator[Chunk]:
        left = sorted(self.rows, key=lambda r: [r[f] for f in by])
        left = [r for r in left if position is None or [encode(r[f]) for f in by] > list(position)]
        while left:
            page, left = left[: size.rows], left[size.rows :]
            yield Chunk(page, tuple(encode(page[-1][f]) for f in by), last=not left)

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        self._do("snapshot")
        yield from self._pages(self.key, position, size)

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        self._do(f"since {encode(since)}")
        assert self.cursor is not None
        every, by = self.rows, self.cursor.name
        self.rows = [r for r in every if r[by] >= since]
        yield from self._pages([by, *self.key], position, size)
        self.rows = every

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        self._do("whole")
        yield self.rows[: most + 1]

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        return [{k: encode(v) for k, v in r.items()} for r in rows]


def rows(*ids: int) -> list[dict[str, Any]]:
    return [{"id": i, "at": T0 + timedelta(hours=i)} for i in ids]


@dataclass
class Got:
    ids: list[Any]
    logs: list[str]
    state: StreamState


def read(
    table: Opened,
    state: StreamState | None = None,
    selection: StreamSelection = ONE,
    now: datetime = SYNC,
    **limits: Any,
) -> Got:
    events = list(TableReader(table, selection, Limits(**limits), lambda: now).read(state))
    ids = [r["id"] for e in events if isinstance(e, RecordBatch) for r in e.records]
    logs = [e.code for e in events if isinstance(e, LogEvent)]
    last = events[-1]
    assert isinstance(last, StateCheckpoint)
    return Got(ids, logs, StreamState.from_json(json.loads(json.dumps(last.state.to_json()))))


def test_a_table_with_the_same_mark_is_left_alone() -> None:
    first = read(Opened(rows(1, 2), mark="m1"))
    assert (first.ids, first.state.mark) == ([1, 2], "m1")
    same = Opened(rows(1, 2), mark="m1")
    again = read(same, first.state, now=SYNC + timedelta(days=30))
    assert (again.ids, again.state, same.did) == ([], first.state, [])  # nor is it read whole after a week
    assert read(Opened(rows(1, 2, 3), mark="m2"), first.state).ids == [2, 3]
    assert read(Opened(rows(1, 2), mark="m1"), first.state, replace(ONE, full_refresh=True)).ids == [1, 2]
    other = Opened(rows(1, 2), mark="m1", cursor=None)
    assert read(other, first.state, StreamSelection("orders")).ids == [1, 2]  # another choice: read by it


def test_a_table_not_read_to_its_end_is_gone_on_with_whatever_its_mark() -> None:
    first = read(Opened(rows(1, 2, 3, 4), mark="m1"), page_rows=2, max_rows=2)
    assert (first.ids, first.state.mode) == ([1, 2], "snapshot")
    assert read(Opened(rows(1, 2, 3, 4), mark="m1"), first.state).ids == [3, 4]


def test_a_key_the_engine_does_not_hold_its_rows_to_is_checked() -> None:
    declared = Opened(rows(1, 1, 2), repeats=True, mark="m1")
    first = read(declared)
    assert (first.ids, first.logs) == ([1, 1, 2], ["declared_key_repeats"])
    assert declared.did == ["not_a_key", "whole"]
    assert (first.state.key, first.state.cursor, first.state.cursor_field) == ((), None, None)
    assert read(Opened(rows(1, 1, 2), repeats=True, mark="m1"), first.state).ids == []
    mended = read(Opened(rows(1, 2, 3), mark="m2"), first.state)
    assert (mended.ids, mended.state.key) == ([1, 2, 3], ("id",))
    held = Opened(rows(1, 2), enforced=True)
    read(held)
    assert held.did == ["snapshot"]
    with pytest.raises(ConnectorError, match="key_not_unique"):
        read(Opened(rows(1, 1), repeats=True), selection=replace(ONE, key=("id",)))


def test_changes_that_cost_too_much_are_read_as_a_snapshot() -> None:
    first = read(Opened(rows(1, 2)))
    since = f"since {encode(T0 + timedelta(hours=2) - Limits().lookback)}"
    dear = Opened(rows(1, 2, 3), dear=frozenset({since}))
    again = read(dear, first.state)
    assert (again.ids, again.logs, again.state.mode) == ([1, 2, 3], ["changes_cost_too_much"], None)
    assert dear.did == [since, "not_a_key", "snapshot"]
    with pytest.raises(ConnectorError, match="cost_limit"):
        read(Opened(rows(1), dear=frozenset({"snapshot"})))

    class Failing(Opened):
        def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
            raise ConnectorError("forbidden")
            yield

    with pytest.raises(ConnectorError, match="forbidden"):  # any other trouble is told
        read(Failing(rows(1, 2)), first.state)


# ------------------------------------------------------------------------------------------- rows that settle in time
DAY = Cursor("day", "datetime", date, settles=timedelta(days=3))


def days(*of: int) -> Opened:
    held = [{"id": f"{d}-{n}", "day": date(2026, 3, d)} for d in of for n in (1, 2)]
    return Opened(held, cursor=DAY, enforced=True)


def test_rows_are_read_again_until_they_settle() -> None:
    choice = StreamSelection("days")  # the engine names the cursor, whatever the owner chose
    first = read(days(1, 2, 3, 4, 5, 6), selection=choice)
    assert (len(first.ids), first.state.cursor) == (12, "2026-03-06")
    later = days(1, 2, 3, 4, 5, 6, 7)
    again = read(later, first.state, choice, now=SYNC + timedelta(days=60))  # never whole again
    assert (later.did, again.ids[0], len(again.ids)) == (["since 2026-03-03"], "3-1", 10)
    assert (again.state.cursor, again.state.boundary) == ("2026-03-07", frozenset())


def test_a_read_that_stopped_among_them_goes_on_there() -> None:
    choice = StreamSelection("days")
    first = read(days(1, 2, 3, 4, 5, 6), selection=choice)
    stopped = read(days(1, 2, 3, 4, 5, 6), first.state, choice, page_rows=3, max_rows=3)
    assert (stopped.ids, stopped.state.mode) == (["3-1", "3-2", "4-1"], "increment")
    assert (stopped.state.position, stopped.state.cursor) == (("2026-03-04", "4-1"), "2026-03-06")
    rest = read(days(1, 2, 3, 4, 5, 6, 7), stopped.state, choice)
    assert rest.ids == ["4-2", "5-1", "5-2", "6-1", "6-2", "7-1", "7-2"]
    assert (rest.state.mode, rest.state.cursor) == (None, "2026-03-07")
