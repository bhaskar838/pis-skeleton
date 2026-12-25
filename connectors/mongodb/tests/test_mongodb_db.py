"""The MongoDB connector against a real MongoDB (P5-T1e, ADR-0172; Docker): the database contract suite, with the
server's profiler for its word on what DCS did; keys of every type in one collection; documents, views and time series;
users that may read some or nothing; and whom it trusts."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from bson import Binary, Code, Decimal128, Int64, MaxKey, MinKey, ObjectId, Regex, Timestamp
from bson.binary import UuidRepresentation
from pymongo import MongoClient
from pymongo.errors import OperationFailure, PyMongoError

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import Issued, authority
from dcs_connector_mongodb import MongoDB
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.base import Target, Tls
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.types import LogEvent, RecordBatch, ResolvedConfig, StreamSelection

pytestmark = pytest.mark.integration

IMAGE = os.environ.get("DCS_TEST_MONGODB_IMAGE", "mongo:8.0")
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
HOST = "db.shop.example"
MARCH = datetime(2026, 3, 1, tzinfo=UTC)
UID = UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")

# An ``_id`` of every type a MongoDB takes for one, and several of a type that compare closely
KEYS: list[Any] = [
    MinKey(), None, float("nan"), float("-inf"), -1, 0, 1.5, Int64(2**60), Decimal128("3.25"), float("inf"), "",
    "$where", "a.b", "' || '1'=='1", "नमस्ते", "z", {}, {"a": 1}, {"a": 1, "b": 2}, {"b": 1}, b"", b"\x00\xff",
    Binary(b"\x01", 128), UID, ObjectId("65f0a1b2c3d4e5f601234567"), ObjectId("65f0a1b2c3d4e5f601234568"), False, True,
    datetime(1890, 1, 1, tzinfo=UTC), MARCH, Timestamp(1, 1), Timestamp(1, 2), Code("f"), MaxKey(),
]  # fmt: skip


@dataclass(frozen=True)
class Shop:
    host: str
    port: int
    root: MongoClient[dict[str, Any]]
    container: Any
    ca: Issued
    shown: Issued
    ca_file: str
    password: str

    def cfg(self, user: str = "dcs_reader", database: str = "shop", **settings: str) -> ResolvedConfig:
        told = {"host": HOST, "database": database, **settings}
        return ResolvedConfig(told, "basic", {"user": user, "password": self.password})

    @contextmanager
    def reach(self, _: ResolvedConfig) -> Iterator[Target]:
        yield Target(HOST, self.host, self.port, Tls(ca_file=self.ca_file))

    def mongosh(self, script: str, user: str, password: str) -> str:
        done = self.container.exec(
            [
                "mongosh",
                "--quiet",
                "-u",
                user,
                "-p",
                password,
                "--authenticationDatabase",
                "admin",
                "--eval",
                script,
            ]
        )
        assert done.exit_code == 0, done.output
        return str(done.output.decode())


def ready(client: MongoClient[Any], seconds: int = 120) -> None:
    """The image starts a server to make the first user, and then the one that listens."""
    until = time.monotonic() + seconds
    while True:
        try:
            client.admin.command("ping")
            return
        except PyMongoError:
            if time.monotonic() > until:
                raise
            time.sleep(0.5)


def fill(db: Any) -> None:
    db.orders.insert_many(
        {
            "_id": i,
            "amount": Decimal128(f"{i * 10}.50"),
            "note": f"note {i}",
            "updated_at": MARCH + timedelta(hours=i),
            "customer": {"name": "Asha", "tags": ["new", "local"]},
            "lines": [{"sku": f"s{i}", "qty": float(i)}],
        }
        for i in range(1, 26)
    )
    db.orders.create_index("updated_at")
    db.every_key.insert_many({"_id": key, "n": n} for n, key in enumerate(KEYS))
    db.mixed_times.insert_many(
        {"_id": n, "at": at}
        for n, at in enumerate(
            [MARCH, "2026-03-02", None, 5, MARCH + timedelta(days=1), MARCH + timedelta(days=1), 7.5, True]
        )
    )
    db.per_day.insert_many(
        {"_id": {"shop": s, "day": MARCH + timedelta(days=d)}, "n": 1} for s in "ab" for d in (0, 1)
    )
    db.awkward.insert_one(
        {
            "_id": UID, "epoch_ms": 1_772_442_600_000.0, "half": 0.1, "money": Decimal128("12345678901234567890.12"),
            "code": Code("function(){}"), "stamp": Timestamp(1772443800, 3), "pattern": Regex("^a", "i"),
            "wide": {f"SKU-{i}": i for i in range(300)}, "a.b": 1, "raw": b"\x00\xff", "none": None, "words": "नमस्ते 😀",
        }
    )  # fmt: skip
    db.create_collection("Shop Floor")
    db["Shop Floor"].insert_one({"_id": 1, "Machine No": 7})
    db.create_collection("readings", timeseries={"timeField": "at", "metaField": "sensor"})
    db.readings.insert_many({"at": MARCH + timedelta(minutes=m), "sensor": "s1", "c": m} for m in range(5))
    db.create_collection("large_orders", viewOn="orders", pipeline=[{"$match": {"_id": {"$gt": 20}}}])


def trap(db: Any) -> None:
    db.items.insert_many({"_id": i} for i in range(3))
    db.many.insert_many({"_id": i} for i in range(4_000))
    smaller = [{"$match": {"$expr": {"$lt": [{"$add": ["$_id", 0]}, "$$i"]}}}, {"$count": "n"}]
    every = {"$lookup": {"from": "many", "let": {"i": "$_id"}, "pipeline": smaller, "as": "below"}}
    db.create_collection("slow", viewOn="many", pipeline=[every, {"$sort": {"below": -1}}])
    db.create_collection("broken", viewOn="items", pipeline=[{"$addFields": {"x": {"$divide": ["$_id", 0]}}}])


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Shop]:
    from testcontainers.core.container import DockerContainer

    folder, password = tmp_path_factory.mktemp("tls"), secrets.token_urlsafe(18)
    ca = authority()
    shown = ca.server(HOST, "localhost")
    (folder / "ca.pem").write_text(ca.pem, encoding="ascii")
    (folder / "server.pem").write_text(shown.pem + shown.key_pem, encoding="ascii")
    folder.chmod(0o755)
    container = (
        DockerContainer(IMAGE, docker_client_kw={"timeout": 300})
        .with_tmpfs_mount("/data/db", "size=1g")
        .with_volume_mapping(str(folder), "/tls", "ro")
        .with_env("MONGO_INITDB_ROOT_USERNAME", "root")
        .with_env("MONGO_INITDB_ROOT_PASSWORD", password)
        .with_exposed_ports(27017)
        .with_command(
            "--tlsMode preferTLS --tlsCertificateKeyFile /tls/server.pem --tlsCAFile /tls/ca.pem"
            " --tlsAllowConnectionsWithoutCertificates --wiredTigerCacheSizeGB 0.5"
        )
    )
    with container:
        host = socket.gethostbyname(container.get_container_host_ip())
        port = int(container.get_exposed_port(27017))
        root: MongoClient[dict[str, Any]] = MongoClient(
            host, port, username="root", password=password, directConnection=True, tz_aware=True,
            uuidRepresentation="standard", serverSelectionTimeoutMS=2_000,
        )  # fmt: skip
        assert root.codec_options.uuid_representation == UuidRepresentation.STANDARD
        with root:
            ready(root)
            fill(root.shop)
            trap(root.traps)
            made = Shop(host, port, root, container, ca, shown, str(folder / "ca.pem"), password)
            # as S-04 shows it: each value written the way JavaScript writes a string
            text = MongoDB(made.reach).spec()["database"]["snippet"]["text"]
            for name, value in (("user", "dcs_reader"), ("password", password), ("database", "shop")):
                text = text.replace("{{" + name + "}}", json.dumps(value)[1:-1])
            assert "ok: 1" in made.mongosh(text, "root", password)
            root.admin.command("grantRolesToUser", "dcs_reader", roles=[{"role": "read", "db": "traps"}])
            for user, roles in (
                ("owner", [{"role": "readWrite", "db": "shop"}]),
                ("nobody", []),
                ("elsewhere", [{"role": "read", "db": "traps"}]),
            ):
                root.admin.command("createUser", user, pwd=password, roles=roles)
            some = {"resource": {"db": "shop", "collection": "orders"}, "actions": ["find"]}
            root.admin.command("createRole", "orders_only", privileges=[some], roles=[])
            root.admin.command("createUser", "partly", pwd=password, roles=["orders_only"])
            root.shop.command("createUser", "local", pwd=password, roles=["read"])
            yield made


def connector(shop: Shop, **limits: Any) -> MongoDB:
    return MongoDB(shop.reach, clock=lambda: NOW, limits=Limits(**limits))


def read(
    shop: Shop, selection: StreamSelection, cfg: ResolvedConfig | None = None, **limits: Any
) -> list[Mapping[str, Any]]:
    events = connector(shop, **limits).read(cfg or shop.cfg(), [selection], {})
    return [r for e in events if isinstance(e, RecordBatch) for r in e.records]


def reason(shop: Shop, stream: str, cfg: ResolvedConfig | None = None, **limits: Any) -> str:
    try:
        read(shop, StreamSelection(stream), cfg, **limits)
    except ConnectorError as exc:
        return exc.reason
    return "ok"


# ------------------------------------------------------------------------------------------------- the contract

READS = ("find", "getMore", "count", "listCollections", "listIndexes", "hello", "endSessions", "killCursors")


def done_by(shop: Shop, user: str) -> list[Mapping[str, Any]]:
    """The commands the server's profiler has of ``user`` in the shop's database."""
    seen = shop.root.shop["system.profile"].find({"user": f"{user}@admin"})
    return [dict(op.get("command") or {}) | {"op": op["op"]} for op in seen]


def not_reading(command: Mapping[str, Any]) -> str | None:
    if command["op"] in ("insert", "update", "remove", "delete"):
        return str(command["op"])
    if (name := next(iter(command))) == "aggregate":
        stages = [next(iter(stage)) for stage in command["pipeline"]]
        return None if stages == ["$group", "$match", "$limit"] else f"aggregate {stages}"
    return None if name in READS else name


def test_mongodb_keeps_the_database_contract(shop: Shop) -> None:
    def touch(n: int) -> None:
        for i in range(1, n + 1):
            shop.root.shop.orders.update_one(
                {"_id": i}, {"$set": {"updated_at": datetime(2037, 1, 1, tzinfo=UTC)}}
            )

    def wrote() -> Sequence[str]:
        did = done_by(shop, "owner")
        assert {"find", "count", "listIndexes"} <= {next(iter(c)) for c in did}  # it was watching
        return [what for c in did if (what := not_reading(c)) is not None]

    shop.root.shop.command("profile", 2)
    try:
        fixture = contract_test.Fixture(
            cfg=shop.cfg(), reach=shop.reach, stream="orders", cursor="updated_at", touch=touch,
            owner=shop.cfg("owner"), wrote=wrote,
        )  # fmt: skip
        assert contract_test.run(MongoDB, fixture, now=NOW) == []
    finally:
        shop.root.shop.command("profile", 0)
        shop.root.shop.orders.update_many(
            {"_id": {"$lte": 3}},
            [{"$set": {"updated_at": {"$dateAdd": {"startDate": MARCH, "unit": "hour", "amount": "$_id"}}}}],
        )


def test_the_watch_would_have_seen_a_write(shop: Shop) -> None:
    client: MongoClient[Any] = MongoClient(
        shop.host, shop.port, username="owner", password=shop.password, directConnection=True
    )
    shop.root.shop.command("profile", 2)
    with client:
        try:
            client.shop.scratch.insert_one({"_id": 1})
            client.shop.scratch.aggregate([{"$merge": {"into": "copied"}}])
            client.shop.scratch.drop()
        finally:
            shop.root.shop.command("profile", 0)
            shop.root.shop.copied.drop()
    assert {not_reading(c) for c in done_by(shop, "owner")} >= {
        "insert",
        "update",
        "aggregate ['$merge']",
        "drop",
    }


def test_the_snippets_user_cannot_write_even_outside_dcs(shop: Shop) -> None:
    client: MongoClient[Any] = MongoClient(
        shop.host, shop.port, username="dcs_reader", password=shop.password, directConnection=True
    )
    with client:
        for write in (
            lambda: client.shop.orders.insert_one({"_id": 99}),
            lambda: client.shop.orders.update_one({"_id": 1}, {"$set": {"note": "z"}}),
            lambda: client.shop.orders.delete_one({"_id": 1}),
            lambda: client.shop.orders.drop(),
            lambda: client.shop.create_collection("dcs_was_here"),
        ):
            with pytest.raises(OperationFailure) as refused:
                write()
            assert refused.value.code == 13


# ------------------------------------------------------------------------------------------------- reading


def test_what_is_there(shop: Shop) -> None:
    found = {t.table: t for t in connector(shop).discover(shop.cfg())}
    assert set(found) == {
        "orders", "every_key", "mixed_times", "per_day", "awkward", "Shop Floor", "readings", "large_orders",
    }  # fmt: skip
    orders = found["orders"]
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("_id",),
        ("updated_at",),
        25,
    )
    assert [(c.name, c.declared) for c in orders.columns] == [
        ("_id", "int"), ("amount", "decimal"), ("note", "string"), ("updated_at", "date"), ("customer", "object"),
        ("lines", "array"),
    ]  # fmt: skip
    assert (found["readings"].primary_key, found["readings"].kind) == ((), "table")
    assert (found["large_orders"].primary_key, found["large_orders"].kind) == ((), "view")
    assert read(shop, StreamSelection(found["Shop Floor"].name)) == [{"_id": 1, "Machine No": 7}]


@pytest.mark.parametrize("page", [1, 2, 7, 1_000])
def test_keys_of_every_type_read_every_document_once(shop: Shop, page: int) -> None:
    """In the server's own order, across types, whatever a page ends at."""
    in_order = [d["n"] for d in shop.root.shop.every_key.find({}, {"n": 1}).sort("_id", 1)]
    assert len(in_order) == len(KEYS)
    assert [r["n"] for r in read(shop, StreamSelection("every_key"), page_rows=page)] == in_order


def test_a_snapshot_goes_on_from_any_key_in_a_later_sync(shop: Shop) -> None:
    one = connector(shop, page_rows=1, max_rows=1)
    seen: list[int] = []
    state: dict[str, Any] = {}
    for _ in range(len(KEYS) + 2):
        kept: Any = None
        for event in one.read(shop.cfg(), [StreamSelection("every_key")], state):
            if isinstance(event, RecordBatch):
                seen += [r["n"] for r in event.records]
            elif not isinstance(event, LogEvent):
                kept = event.state
        if kept is None or kept.mode is None:
            break
        state = {"every_key": type(kept).from_json(json.loads(json.dumps(kept.to_json())))}
    assert seen == [d["n"] for d in shop.root.shop.every_key.find({}, {"n": 1}).sort("_id", 1)]


def test_a_cursor_reads_its_own_type_and_the_rest_with_the_whole(shop: Shop) -> None:
    selection = StreamSelection("mixed_times", cursor="at")
    first = connector(shop, lookback=timedelta(0), page_rows=1)
    events = list(first.read(shop.cfg(), [selection], {}))
    assert len([r for e in events if isinstance(e, RecordBatch) for r in e.records]) == 8
    state = next(e.state for e in reversed(events) if not isinstance(e, RecordBatch | LogEvent))
    assert state.cursor == "2026-03-02T00:00:00+00:00"
    shop.root.shop.mixed_times.insert_many(
        [
            {"_id": 100, "at": MARCH + timedelta(days=2)},
            {"_id": 101, "at": MARCH - timedelta(days=2)},
            {"_id": 102, "at": 9},
        ]
    )
    try:
        later = first.read(shop.cfg(), [selection], {"mixed_times": state})
        assert [r["_id"] for e in later if isinstance(e, RecordBatch) for r in e.records] == [4, 5, 100]
        # 4 and 5 stand at the cursor: a snapshot keeps no list of what it read there
    finally:
        shop.root.shop.mixed_times.delete_many({"_id": {"$gte": 100}})


def test_documents_keep_what_the_server_holds(shop: Shop) -> None:
    (row,) = read(shop, StreamSelection("awkward"))
    wide = row.pop("wide")
    assert json.loads(wide)["SKU-299"] == 299
    assert row == {
        "_id": str(UID), "epoch_ms": 1_772_442_600_000, "half": "0.1", "money": "12345678901234567890.12",
        "code": "function(){}", "stamp": "2026-03-02T09:30:00+00:00", "pattern": "/^a/", "a.b": 1, "raw": "\\x00ff",
        "none": None, "words": "नमस्ते 😀",
    }  # fmt: skip
    assert read(shop, StreamSelection("orders"))[0] == {
        "_id": 1, "amount": "10.50", "note": "note 1", "updated_at": "2026-03-01T01:00:00+00:00",
        "customer": {"name": "Asha", "tags": [
            {"_key": "1/customer.tags/1", "_parent_key": "1", "value": "new"},
            {"_key": "1/customer.tags/2", "_parent_key": "1", "value": "local"},
        ]},
        "lines": [{"_key": "1/lines/1", "_parent_key": "1", "sku": "s1", "qty": 1}],
    }  # fmt: skip
    days = read(shop, StreamSelection("per_day"), page_rows=1)
    assert [(r["_id.shop"], r["_id.day"][:10]) for r in days] == [
        ("a", "2026-03-01"), ("a", "2026-03-02"), ("b", "2026-03-01"), ("b", "2026-03-02"),
    ]  # fmt: skip
    assert days[0]["_id"] == '{"shop":"a","day":"2026-03-01T00:00:00+00:00"}'


def test_views_and_time_series_are_read_whole_or_by_a_named_key(shop: Shop) -> None:
    assert len(read(shop, StreamSelection("readings"))) == 5
    assert len(read(shop, StreamSelection("large_orders"))) == 5
    assert [r["_id"] for r in read(shop, StreamSelection("large_orders", key=("_id",)), page_rows=2)] == [
        21,
        22,
        23,
        24,
        25,
    ]
    with pytest.raises(ConnectorError) as refused:  # five readings of one sensor
        read(shop, StreamSelection("readings", key=("sensor",)))
    assert refused.value.reason == "key_not_unique"
    assert len(read(shop, StreamSelection("readings", key=("sensor", "at")), page_rows=2)) == 5


def test_a_view_that_is_slow_or_broken_harms_only_itself(shop: Shop) -> None:
    traps = shop.cfg(database="traps")
    found = {t.table: t for t in connector(shop, statement_timeout_s=1).discover(traps)}
    assert (
        set(found) == {"items", "many", "slow", "broken"}
        and found["items"].columns
        and not found["slow"].columns
    )
    began = time.monotonic()
    assert reason(shop, "slow", traps, statement_timeout_s=1) == "timed_out"
    assert time.monotonic() - began < 10
    assert reason(shop, "broken", traps) == "vendor_error"
    assert reason(shop, "items", traps) == "ok"
    assert reason(shop, "gone", traps) == "not_found"


# ------------------------------------------------------------------------------------------------- users and trust


def test_a_user_sees_what_it_may_read(shop: Shop) -> None:
    one = connector(shop)
    assert [t.table for t in one.discover(shop.cfg("partly"))] == ["orders"]
    assert len(read(shop, StreamSelection("orders"), shop.cfg("partly"))) == 25
    assert one.check(shop.cfg("nobody")).reason == "forbidden"
    assert one.check(shop.cfg("elsewhere")).reason in ("forbidden", "not_found")
    assert one.check(shop.cfg(database="nowhere")).reason in ("forbidden", "not_found")
    assert one.check(shop.cfg("owner", database="Shop")).reason in ("forbidden", "not_found", "vendor_error")
    assert one.check(shop.cfg("local")).reason == "unauthorized"  # made in another database than ``admin``
    assert one.check(shop.cfg("local", auth_database="shop")).ok


def trusting(shop: Shop, tls: SourceTls | None, host: str = HOST, port: int | None = None) -> str:
    """The connector behind the worker's own way to a database, which finds the port itself when none is typed."""

    @contextmanager
    def reach(cfg: ResolvedConfig) -> Iterator[Target]:
        settings = {**cfg.settings, "host": host, **({} if port is None else {"port": port})}
        way = database_reach(
            {"hosts": ["host"]}, (), lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))], tls, usual_port=27017
        )
        with way(ResolvedConfig(settings, "basic", {})) as target:
            assert target.port == (port or 27017)
            yield replace(target, address=shop.host, port=shop.port)

    result = MongoDB(reach, limits=Limits(connect_timeout_s=5)).check(shop.cfg())
    return "ok" if result.ok else str(result.reason)


def test_a_server_is_trusted_by_what_its_owner_chose(shop: Shop) -> None:
    own = SourceTls("ca", shop.ca.pem)
    assert trusting(shop, own) == trusting(shop, own, port=27018) == "ok"
    assert trusting(shop, None) == "tls_failed"  # no public CA signed it
    assert trusting(shop, SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
    assert trusting(shop, own, host="other.example") == "tls_failed"
    assert trusting(shop, SourceTls("ca", shop.ca.pem, check_name=False), host="other.example") == "ok"
    assert trusting(shop, SourceTls("pinned", shop.shown.pem, check_name=False)) == "ok"
    other = shop.ca.server(HOST)
    assert trusting(shop, SourceTls("pinned", other.pem, check_name=False)) == "tls_failed"


def test_the_certificate_the_server_shows(shop: Shop) -> None:
    assert connector(shop).server_certificate(shop.cfg()) == shop.shown.der


def test_nothing_of_dcs_stays_behind(shop: Shop, tmp_path: Path) -> None:
    """Every connection says who it is, and is closed."""
    read(shop, StreamSelection("orders"))
    for _ in range(50):
        ops = shop.root.admin.command(
            "aggregate", 1, pipeline=[{"$currentOp": {"allUsers": True, "idleConnections": True}}], cursor={}
        )
        ours = [o for o in ops["cursor"]["firstBatch"] if re.fullmatch("dcs", str(o.get("appName", "")))]
        if not ours:
            return
        time.sleep(0.1)
    raise AssertionError(f"{len(ours)} connections stayed open")
