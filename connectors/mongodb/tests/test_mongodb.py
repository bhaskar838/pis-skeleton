"""The MongoDB connector without a MongoDB (ADR-0172): its spec, how it connects and to whom, the commands it sends,
what it keeps of a document, how positions are kept and compared, and the reasons it gives. ``mongo_wire`` answers the
driver; ``test_mongodb_db.py`` runs the connector against a real server."""

from __future__ import annotations

import logging
import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import bson
import pytest
from bson import Binary, Code, DBRef, Decimal128, Int64, MaxKey, MinKey, ObjectId, Regex, Timestamp
from bson.datetime_ms import DatetimeMS
from bson.errors import BSONError, InvalidBSON
from mongo_wire import Answer, Wire, batch, refusal, wire
from pymongo.errors import AutoReconnect, NetworkTimeout, OperationFailure

from control_api.certificates_testing import authority, issue
from dcs_connector_mongodb import MongoDB
from dcs_connector_mongodb import connector as module
from dcs_connector_mongodb.documents import (
    EXACT,
    MAX_DEPTH,
    MAX_FIELDS,
    MAX_PLAIN,
    after,
    again,
    bare,
    columns,
    compares,
    far,
    kept,
    number,
    record,
)
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import Target, Tls
from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.sql.reading import Limits, PageSize
from dcs_connector_sdk.types import LogEvent, RecordBatch, ResolvedConfig, StreamSelection
from dcs_contracts.connector_spec import is_database

PASSWORD = "a-password-of-some-length"
CFG = ResolvedConfig(
    {"host": "db.shop.example", "database": "shop"}, "basic", {"user": "dcs_reader", "password": PASSWORD}
)
AT = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
OID = ObjectId("65f0a1b2c3d4e5f601234567")
CLASHES = stream_name(None, "a b")  # a collection named as another one's stream


@contextmanager
def nowhere(cfg: ResolvedConfig) -> Iterator[Target]:  # pragma: no cover - never entered
    raise AssertionError("no test here reaches a server")
    yield


def to(server: Wire, tls: Tls | None = None, host: str = "db.shop.example", **limits: Any) -> MongoDB:
    @contextmanager
    def reach(_: ResolvedConfig) -> Iterator[Target]:
        yield Target(host, "127.0.0.1", server.port, tls or Tls("none"))

    return MongoDB(reach, limits=Limits(**{"connect_timeout_s": 3, **limits}))


def listing(*names: str, **others: str) -> Answer:
    kinds = [(n, "collection") for n in names] + list(others.items())
    return lambda _: batch([{"name": n, "type": t} for n, t in kinds])


def outcome(connector: MongoDB) -> str:
    result = connector.check(CFG)
    return "ok" if result.ok else str(result.reason)


# ------------------------------------------------------------------------------------------------- the spec


def test_the_spec_is_a_database_whose_user_may_read_one_database() -> None:
    connector = MongoDB(nowhere)
    spec = connector.spec()
    assert is_database(spec)
    assert (spec["database"]["engine"], spec["database"]["namespace"]) == ("mongodb", "database")
    text = spec["database"]["snippet"]["text"]
    assert "roles: [{ role: 'read', db: '{{database}}' }]" in text and "Write" not in text
    assert connector.settings_errors(CFG) == []  # neither a port nor a sign-in database
    bad = ResolvedConfig({"port": 0, "database": "a b", "auth_database": "a/b"}, "basic", {"user": "a b"})
    assert set(connector.settings_errors(bad)) == {
        "/: required",  # the host
        "/auth_database: pattern",
        "/database: pattern",
        "/port: minimum",
        "/credentials/password: required",
        "/credentials/user: pattern",
    }


# ------------------------------------------------------------------------------------------------- connecting


def test_the_certificate_is_the_typed_hosts_whatever_address_was_checked(tmp_path: Path) -> None:
    ca = authority()
    shown = ca.server("db.shop.example")
    file, pin, others = tmp_path / "ca.pem", tmp_path / "pin.pem", tmp_path / "others.pem"
    file.write_text(ca.pem, encoding="ascii")
    pin.write_text(shown.pem, encoding="ascii")
    others.write_text(authority().pem, encoding="ascii")
    own = Tls(ca_file=str(file))
    with wire({"listCollections": listing("orders")}, PASSWORD, issued=shown) as server:
        assert outcome(to(server, own)) == "ok"
        assert server.signed_in > 0
        assert outcome(to(server, Tls("verify", str(pin), shown.sha256, check_name=False))) == "ok"
        assert outcome(to(server, Tls(ca_file=str(file), check_name=False), "elsewhere.example")) == "ok"
        signed_in = server.signed_in
        assert outcome(to(server, own, "elsewhere.example")) == "tls_failed"
        assert outcome(to(server, Tls())) == "tls_failed"  # no public CA signed it
        assert outcome(to(server, Tls(ca_file=str(others)))) == "tls_failed"
        assert outcome(to(server, Tls("verify", str(pin), "0" * 64, check_name=False))) == "tls_failed"
        assert server.signed_in == signed_in


def test_the_driver_holds_every_connection_of_its_own_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first look is not what protects the password: with it gone, the driver still refuses another server."""
    ca, other = authority(), issue("stone-01")
    file = tmp_path / "ca.pem"
    file.write_text(ca.pem, encoding="ascii")
    monkeypatch.setattr(MongoDB, "_answers", lambda *_: None)
    answers = {"listCollections": listing("orders")}
    for shown, host in ((other, "db.shop.example"), (ca.server("db.shop.example"), "elsewhere.example")):
        with wire(answers, PASSWORD, issued=shown) as server:
            assert outcome(to(server, Tls(ca_file=str(file)), host, connect_timeout_s=1)) == "unreachable"
            assert server.signed_in == 0
    with wire(answers, PASSWORD, issued=ca.server("db.shop.example")) as server:
        assert outcome(to(server, Tls(ca_file=str(file)))) == "ok"


def test_a_server_without_tls_is_refused_unless_tunnelled() -> None:
    with wire({"listCollections": listing("orders")}, PASSWORD) as server:
        assert outcome(to(server, Tls())) == "tls_failed"
        assert server.signed_in == 0
        assert outcome(to(server)) == "ok"


def test_a_check_says_what_is_wrong() -> None:
    with wire({"listCollections": listing()}, PASSWORD) as server:
        assert outcome(to(server)) == "not_found"  # a database that is not there lists nothing
        for code in (18, 11, 8000):
            server.refuse = code
            assert outcome(to(server)) == "unauthorized"
        server.refuse = 13
        assert outcome(to(server)) == "forbidden"
    with wire({}, "another password") as server:
        assert outcome(to(server)) == "unauthorized"
    with wire({}, PASSWORD, version=8) as server:  # MongoDB 4.2
        assert outcome(to(server)) == "version_unsupported"
    with wire({"listCollections": lambda _: refusal(13)}, PASSWORD) as server:
        assert outcome(to(server)) == "forbidden"
    with wire({}, PASSWORD) as server:
        server.silent = True
        assert outcome(to(server, connect_timeout_s=1)) == "unreachable"
    assert outcome(to(server)) == "unreachable"  # it is gone


def test_a_check_that_takes_too_long_to_say_who_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*_: Any, **__: Any) -> Any:
        raise NetworkTimeout("a message")

    with wire({"listCollections": listing("orders")}, PASSWORD) as server:
        monkeypatch.setattr(module.Database, "command", slow)
        assert outcome(to(server)) == "unreachable"


def test_an_ipv6_address_is_dialled_as_one() -> None:
    client = MongoDB(nowhere)._client(CFG, Target("db.shop.example", "2001:db8::7", 27017), None)
    assert client.topology_description.server_descriptions().keys() == {("2001:db8::7", 27017)}
    assert client.options.direct_connection and not client.options.retry_writes


def test_reasons_come_from_numbers_and_types() -> None:
    connector = MongoDB(nowhere)
    for code, reason in (
        (13, "forbidden"), (8000, "forbidden"), (18, "unauthorized"), (26, "not_found"), (50, "timed_out"),
        (43, "timed_out"), (91, "unreachable"), (13436, "unreachable"), (2, "vendor_error"), (None, "vendor_error"),
    ):  # fmt: skip
        assert connector.reason_for(OperationFailure("a message", code)) == reason, code
    assert connector.reason_for(NetworkTimeout("a message")) == "timed_out"
    assert connector.reason_for(AutoReconnect("a message")) == "unreachable"
    assert connector.reason_for(InvalidBSON("a message")) == "vendor_error"


# ------------------------------------------------------------------------------------------------- finding

ORDERS = [
    {
        "_id": i,
        "updatedAt": datetime(2026, 3, i, tzinfo=UTC),
        "total": Decimal128(f"{i}.50"),
        "lines": [{"sku": "a"}],
    }
    for i in range(1, 8)
]


def test_what_is_there_and_what_the_server_was_asked() -> None:
    def found(command: Mapping[str, Any]) -> Mapping[str, Any]:
        if command["find"] == "broken":
            return refusal(16608)
        docs = ORDERS if command.get("sort", {"_id": 1}).get("_id") == 1 else ORDERS[::-1]
        return batch(docs[: command["limit"]])

    answers: dict[str, Answer] = {
        "listCollections": listing(
            "orders", "a b", CLASHES, "system.users", recent="view", readings="timeseries", broken="view"
        ),
        "listIndexes": lambda _: batch(
            [{"key": {"_id": 1}, "name": "_id_"}, {"key": {"updatedAt": -1}, "name": "x"}]
        ),
        "count": lambda _: {"ok": 1.0, "n": 7},
        "find": found,
    }
    with wire(answers, PASSWORD) as server:
        connector = to(server, statement_timeout_s=60)
        tables = {t.table: t for t in connector.tables(CFG).tables}
        assert connector.tables(CFG).left_out == 2  # two collections whose names make one stream
        assert {n for c in server.asked for n in (next(iter(c)),)} == {
            "listCollections",
            "find",
            "count",
            "listIndexes",
        }
        lists = next(c for c in server.asked if "listCollections" in c)
        assert (lists["nameOnly"], lists["authorizedCollections"], lists["$db"]) == (True, True, "shop")
        assert {c["maxTimeMS"] for c in server.asked if "find" in c} == {5_000}
    assert sorted(tables) == ["broken", "orders", "readings", "recent"]
    orders = tables["orders"]
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("_id",),
        ("updatedAt",),
        7,
    )
    assert [(c.name, c.declared, c.nullable, c.cursor) for c in orders.columns] == [
        ("_id", "int", False, "number"),
        ("updatedAt", "date", False, "datetime"),
        ("total", "decimal", False, "number"),
        ("lines", "array", False, None),
    ]
    for name, kind in (("recent", "view"), ("readings", "table"), ("broken", "view")):
        assert (tables[name].kind, tables[name].primary_key, tables[name].cursor_candidates) == (kind, (), ())
    assert tables["recent"].columns == orders.columns and tables["broken"].columns == ()


def test_a_collection_of_large_documents_is_looked_at_by_a_few(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "SAMPLE_BYTES", 100)
    with wire({"find": lambda _: batch(ORDERS)}, PASSWORD) as server, to(server).session(CFG) as session:
        assert len(session.sample("orders", keyed=True)) < 7


# ------------------------------------------------------------------------------------------------- reading


def comes_after(where: Mapping[str, Any]) -> int:
    """What ``documents.after`` asks for by an ``_id`` of whole numbers."""
    return int(where["$or"][0]["_id"]["$gt"])


def by_key(command: Mapping[str, Any]) -> Mapping[str, Any]:
    past = comes_after(command["filter"]) if command["filter"] else 0
    return batch([o for o in ORDERS if o["_id"] > past][: command["limit"]])


def test_a_snapshot_goes_on_after_the_last_document() -> None:
    with wire({"listCollections": listing("orders"), "find": by_key}, PASSWORD, version=16) as server:
        events = list(to(server, page_rows=3).read(CFG, [StreamSelection("orders")], {}))
        records = [r for e in events if isinstance(e, RecordBatch) for r in e.records]
        pages = [c for c in server.asked if "find" in c]
    assert [r["_id"] for r in records] == [1, 2, 3, 4, 5, 6, 7]
    assert records[0] == {
        "_id": 1,
        "updatedAt": "2026-03-01T00:00:00+00:00",
        "total": "1.50",
        "lines": [{"_key": "1/lines/1", "_parent_key": "1", "sku": "a"}],
    }
    assert [p["limit"] for p in pages] == [3, 3, 3]
    assert all(p["sort"] == {"_id": 1} and p["allowDiskUse"] for p in pages)  # MongoDB 5: asked for


def test_a_newer_server_sorts_on_disk_unasked() -> None:
    with wire({"listCollections": listing("orders"), "find": by_key}, PASSWORD, version=17) as server:
        list(to(server).read(CFG, [StreamSelection("orders")], {}))
        assert not any("allowDiskUse" in c for c in server.asked)


def test_a_page_of_large_documents_ends_early(monkeypatch: pytest.MonkeyPatch) -> None:
    size = len(bson.encode(ORDERS[0]))
    monkeypatch.setattr(module, "PAGE_BYTES", 2 * size)
    with (
        wire({"listCollections": listing("orders"), "find": by_key}, PASSWORD) as server,
        to(server).opened(CFG, StreamSelection("orders")) as table,
    ):
        chunks = list(table.snapshot(None, PageSize(100)))
        assert [len(c.rows) for c in chunks] == [2, 2, 2, 1]
        assert [c.last for c in chunks] == [False, False, False, True]
        assert [c.position for c in chunks] == [(f'{{"$numberInt": "{i}"}}',) for i in (2, 4, 6, 7)]
        assert [len(rows) for rows in table.whole(100)] == [2, 2, 2, 1]


def test_an_increment_asks_for_what_changed_since() -> None:
    asked: list[Mapping[str, Any]] = []

    def found(command: Mapping[str, Any]) -> Mapping[str, Any]:
        asked.append(command)
        if command.get("sort") == {"updatedAt": -1}:
            return batch(ORDERS[-1:])
        return batch(ORDERS[-2:][: command["limit"]] if len(asked) < 4 else [])

    since = datetime(2026, 3, 6, tzinfo=UTC)
    with (
        wire({"listCollections": listing("orders"), "find": found}, PASSWORD) as server,
        to(server).opened(CFG, StreamSelection("orders", cursor="updatedAt")) as table,
    ):
        assert table.high_water() == "2026-03-07T00:00:00+00:00"
        (page,) = table.increment(since, None, PageSize(2))  # and nothing after it
        assert (len(page.rows), page.last) == (2, False)
    assert asked[0]["filter"] == {"updatedAt": {"$type": ["date", "number"]}}
    assert (asked[1]["filter"], asked[1]["limit"]) == ({"updatedAt": {"$type": "date"}}, 1)
    first, then = asked[2], asked[3]
    assert first["filter"] == {"updatedAt": {"$gte": since.replace(tzinfo=None)}}
    assert first["sort"] == {"updatedAt": 1, "_id": 1}
    late = datetime(2026, 3, 7)  # noqa: DTZ001 - as the driver reads it back here
    bound, ways = then["filter"]["$and"]
    assert bound == {"updatedAt": {"$gte": late}}
    assert ways["$or"][0] == {"updatedAt": {"$gt": late}} and ways["$or"][1]["$or"][0] == {"_id": {"$gt": 7}}


def test_a_field_with_nothing_to_compare_is_no_cursor() -> None:
    with (
        wire({"listCollections": listing("orders"), "find": lambda _: batch([])}, PASSWORD) as server,
        to(server).opened(CFG, StreamSelection("orders", cursor="updatedAt")) as table,
    ):
        assert table.cursor is None


def test_numbers_are_a_cursor_too() -> None:
    docs = [{"_id": 1, "seq": 5.0}, {"_id": 2, "seq": Int64(9)}, {"_id": 3, "seq": Decimal128("7.5")}]
    with (
        wire({"listCollections": listing("orders"), "find": lambda _: batch(docs)}, PASSWORD) as server,
        to(server).opened(CFG, StreamSelection("orders", cursor="seq")) as table,
    ):
        assert table.cursor is not None and table.cursor.kind == "number"
        list(table.increment(Decimal("7.5"), None, PageSize(10)))
        assert server.asked[-1]["filter"] == {"seq": {"$gte": Decimal128("7.5")}}
        assert table.high_water() == 5
        assert server.asked[-1]["filter"] == {"seq": {"$type": "number"}}


def test_a_collection_that_cannot_be_named_is_refused() -> None:
    with wire({"listCollections": listing("orders", "a b", CLASHES)}, PASSWORD) as server:
        for selection, reason in (
            (StreamSelection("gone"), "not_found"),
            (StreamSelection(CLASHES), "not_found"),  # two of them
            (StreamSelection("orders", cursor="a.b"), "invalid_settings"),
            (StreamSelection("orders", key=("$x",)), "invalid_settings"),
        ):
            with pytest.raises(ConnectorError) as refused, to(server).opened(CFG, selection):
                pass  # pragma: no cover
            assert refused.value.reason == reason


def test_a_named_key_must_tell_documents_apart() -> None:
    empty: list[Mapping[str, Any]] = []
    twice: list[Mapping[str, Any]] = []
    answers: dict[str, Answer] = {
        "listCollections": listing(recent="view"),
        "find": lambda _: batch(empty),
        "aggregate": lambda _: batch(twice),
    }
    with (
        wire(answers, PASSWORD) as server,
        to(server).opened(CFG, StreamSelection("recent", key=("shop", "day"))) as table,
    ):
        assert not table.not_a_key()
        asked = {next(iter(c)): c for c in server.asked}
        assert asked["find"]["filter"] == {
            "$or": [{"shop": None}, {"day": None}, {"shop": {"$type": "array"}}, {"day": {"$type": "array"}}]
        }
        assert asked["aggregate"]["pipeline"][0]["$group"]["_id"] == {"0": "$shop", "1": "$day"}
        twice.append({"_id": {}, "n": 2})
        assert table.not_a_key()
        empty.append({"_id": 1})
        assert table.not_a_key()


def test_a_view_is_read_whole_and_says_so() -> None:
    answers = {"listCollections": listing(recent="view"), "find": lambda _: batch(ORDERS[:2])}
    with wire(answers, PASSWORD) as server:
        events = list(to(server).read(CFG, [StreamSelection("recent")], {}))
        assert "sort" not in server.asked[-1]
    assert [len(e.records) for e in events if isinstance(e, RecordBatch)] == [2]
    assert not [e for e in events if isinstance(e, LogEvent) and e.level == "error"]


def test_a_document_nested_past_reason_is_the_servers_mistake(monkeypatch: pytest.MonkeyPatch) -> None:
    def deep(*_: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(module.bson, "decode", deep)
    with pytest.raises(BSONError):
        module._decoded(module.Raw(bson.encode({})), EXACT)


def test_the_driver_logs_nothing_it_was_asked() -> None:
    assert logging.getLogger("pymongo").level == logging.WARNING


# ------------------------------------------------------------------------------------------------- values


def test_values_are_what_every_databases_are() -> None:
    uid = UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")
    counts: dict[str, int] = {}
    doc = {
        "_id": OID, "whole": 1_772_442_600_000.0, "half": 0.5, "huge": 1e300, "nan": math.nan, "inf": -math.inf,
        "long": Int64(2**60), "money": Decimal128("1999.90"), "yes": True, "at": AT, "far": DatetimeMS(253402300800000),
        "stamp": Timestamp(1772443800, 3), "uid": uid, "raw": b"\x00\xff", "pattern": Regex("^a", "i"),
        "bytes_pattern": Regex(b"^b"), "code": Code("function(){}"), "least": MinKey(), "most": MaxKey(),
        "ref": DBRef("users", OID), "tags": ["a", None, 2], "none": None, "a.b": 1,
    }  # fmt: skip
    assert record(doc, ("_id",), 1_000, counts) == {
        "_id": str(OID), "whole": 1_772_442_600_000, "half": "0.5", "huge": "1e+300", "nan": "NaN", "inf": "-Infinity",
        "long": 2**60, "money": "1999.90", "yes": True, "at": "2026-03-02T09:30:00+00:00",
        "far": "+010000-01-01T00:00:00+00:00", "stamp": "2026-03-02T09:30:00+00:00", "uid": str(uid), "raw": "\\x00ff",
        "pattern": "/^a/", "bytes_pattern": "/^b/", "code": "function(){}", "least": "MinKey", "most": "MaxKey",
        "ref": {"$ref": "users", "$id": str(OID)}, "tags": ["a", None, 2], "none": None, "a.b": 1,
    }  # fmt: skip
    assert counts == {}


@pytest.mark.parametrize(
    ("moment", "text"),
    [
        (datetime(9999, 12, 31, tzinfo=UTC), "+009999-12-31T00:00:00+00:00"),
        (DatetimeMS(253402300800000), "+010000-01-01T00:00:00+00:00"),
        (DatetimeMS(8_640_000_000_000_000), "+275760-09-13T00:00:00+00:00"),  # the last JavaScript knows
        (DatetimeMS(-8_640_000_000_000_000), "-271821-04-20T00:00:00+00:00"),
        (DatetimeMS(-62167219200001), "-000001-12-31T23:59:59.999000+00:00"),
    ],
)
def test_dates_outside_pythons_years(moment: Any, text: str) -> None:
    ms = moment if isinstance(moment, DatetimeMS) else DatetimeMS(moment)
    assert far(ms) == text


def test_what_a_row_cannot_hold_is_one_text() -> None:
    deep: Any = 1
    for _ in range(MAX_DEPTH + 5):
        deep = {"a": deep}
    wide = {f"SKU-{i}": i for i in range(MAX_FIELDS + 1)}
    vector, lines = [0.5] * (MAX_PLAIN + 1), [{"n": 1}] * (MAX_PLAIN + 1)
    counts: dict[str, int] = {}
    doc = {"_id": 1, "deep": deep, "wide": wide, "note": "x" * 5_000, "vector": vector, "lines": lines}
    out = record(doc, ("_id",), 4_000, counts)
    assert out["wide"].startswith('{"SKU-0":') and out["note"] is None
    assert out["vector"].startswith("[0.5,0.5,") and out["lines"] == lines  # rows, however many
    inner = out["deep"]
    while isinstance(inner, dict):
        inner = inner["a"]
    assert isinstance(inner, str) and inner.endswith("}")
    assert counts == {"value_as_text": 3, "value_too_large": 1}


def test_a_key_of_several_fields_is_one_column_with_them_beside() -> None:
    doc = {"_id": {"shop": 4, "day": AT}, "n": {"_id": {"a": 1}}, "list": [1]}
    assert record(doc, ("_id", "list"), 1_000, {}) == {
        "_id": '{"shop":4,"day":"2026-03-02T09:30:00+00:00"}',
        "_id.shop": 4,
        "_id.day": "2026-03-02T09:30:00+00:00",
        "n": {"_id": {"a": 1}},
        "list": "[1]",
    }


# ------------------------------------------------------------------------------------------------- order


def test_after_says_later_across_types() -> None:
    later = after(["_id"], [OID])["$or"]
    assert later[0] == {"_id": {"$gt": OID}}
    assert later[1]["_id"]["$type"][:2] == ["bool", "date"] and later[1]["_id"]["$type"][-1] == "maxKey"
    assert after(["_id"], [None])["$or"][1]["_id"]["$type"][0] == "number"
    assert after(["_id"], [MaxKey()]) == {"$or": [{"_id": {"$gt": MaxKey()}}]}  # nothing sorts later
    for nan in (math.nan, Decimal128("NaN")):
        assert after(["_id"], [nan])["$or"][0] == {"_id": {"$gte": -math.inf}}
    assert (
        after(["_id"], [True])["$or"][1]["_id"]["$type"][0] == "date"
    )  # no number, for all that Python says
    assert after(["_id"], [Code("x")])["$or"][1]["_id"]["$type"] == ["maxKey"]  # nor a string
    two = after(["a", "b"], [1, "x"])["$or"]
    assert two[2]["$and"][0] == {"a": {"$eq": 1}} and two[2]["$and"][1]["$or"][0] == {"b": {"$gt": "x"}}
    with pytest.raises(TypeError, match="does not order: set"):
        after(["_id"], [{1}])


def test_a_position_loses_nothing() -> None:
    values = [
        MinKey(), None, 1, Int64(1), 1.0, Decimal128("1.50"), "it's", {"b": 1, "a": 2}, [1, "x"], Binary(b"\x00", 128),
        OID, True, DatetimeMS(-62167219200001), Timestamp(5, 6), Regex("^a", "i"), Code("f", {"x": 1}), MaxKey(),
    ]  # fmt: skip
    for value in values:
        back = again(kept(value))
        assert back == value and type(back) is type(value), value
        assert bson.encode({"v": back}) == bson.encode({"v": value})  # the server sees the same


def test_the_numbers_a_filter_takes() -> None:
    assert number(Decimal(5)) == 5 and isinstance(number(Decimal(5)), int)
    assert number(Decimal("5.5")) == Decimal128("5.5")
    assert number(Decimal(2**64)) == Decimal128(str(2**64))


# ------------------------------------------------------------------------------------------------- shape


def test_columns_are_what_some_documents_have() -> None:
    sample: list[Mapping[str, Any]] = [
        {"_id": OID, "a": 1, "mixed": "x", "when": AT, "a.b": AT, "gone": None},
        {"_id": OID, "a": 2.5, "mixed": 3, "when": None, "$x": 1, "uid": UUID(int=1), "yes": True},
        {"_id": OID, "a": Int64(2), "mixed": "y", "ref": DBRef("u", 1)},
    ]
    assert [(c.name, c.declared, c.nullable, c.cursor) for c in columns(sample)] == [
        ("_id", "objectId", False, None),
        ("a", "double | int | long", False, "number"),
        ("mixed", "string | int", False, "number"),
        ("when", "date", True, "datetime"),
        ("a.b", "date", True, None),  # a query would look inside ``a``
        ("gone", "null", True, None),
        ("$x", "int", True, None),
        ("uid", "binData", True, None),
        ("yes", "bool", True, None),
        ("ref", "object", True, None),
    ]
    assert compares([("string", 9), ("date", 2), ("int", 3)]) == "number"
    assert compares([("string", 9)]) is None


def test_bare_leaves_what_needs_nothing() -> None:
    assert bare([DBRef("u", 1, "other"), "x"]) == [{"$ref": "u", "$id": 1, "$db": "other"}, "x"]
