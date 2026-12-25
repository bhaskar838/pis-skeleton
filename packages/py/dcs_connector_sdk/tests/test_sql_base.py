"""``TableConnector`` without SQL (ADR-0172): an engine that gives only ``probe``, ``find`` and ``opened`` is read by
the shared rules, and the contract suite takes it."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib.metadata import entry_points
from typing import Any

import pytest

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.base import TableConnector, Target
from dcs_connector_sdk.sql.contract_test import Fixture
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.sql.odbc import Odbc
from dcs_connector_sdk.sql.reading import Chunk, Cursor, PageSize, Position
from dcs_connector_sdk.sql.testing import SPEC, SYNC, T0
from dcs_connector_sdk.sql.values import Scalar, encode
from dcs_connector_sdk.types import (
    CheckReason,
    ColumnInfo,
    RecordBatch,
    ResolvedConfig,
    StreamDescriptor,
    StreamSelection,
)
from dcs_contracts.connector_spec import on_the_machine

KEY = "a-long-enough-key"
CFG = ResolvedConfig({"path": "shelf"}, "api_key", {"key": KEY})
AT = Cursor("at", "datetime", datetime)


class ShelfError(Exception):
    pass


@dataclass
class Shelf:
    """What the engine holds, and what was done to it."""

    orders: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "_id": i,
                "at": T0 + timedelta(hours=i),
                "lines": [{"sku": f"s{i}", "qty": i}],
                "who": {"n": "A"},
            }
            for i in range(1, 8)
        ]
    )
    notes: list[dict[str, Any]] = field(default_factory=lambda: [{"text": "a"}, {"text": None}])
    did: list[str] = field(default_factory=list)


SHELF = Shelf()


def plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    return [plain(v) for v in value] if isinstance(value, list) else encode(value)


@dataclass
class Opened:
    rows: list[dict[str, Any]]
    key: tuple[str, ...]
    cursor: Cursor | None
    enforced: bool = True
    mark: str | None = None

    def not_a_key(self) -> bool:
        return False

    def high_water(self) -> Scalar:
        return encode(max((r["at"] for r in self.rows), default=None))

    def _pages(
        self, rows: list[dict[str, Any]], by: Sequence[str], position: Position | None, size: PageSize
    ) -> Iterator[Chunk]:
        left = sorted(rows, key=lambda r: [r[f] for f in by])
        left = [r for r in left if position is None or [encode(r[f]) for f in by] > list(position)]
        while left:
            page, left = left[: size.rows], left[size.rows :]
            yield Chunk(page, tuple(encode(page[-1][f]) for f in by), last=not left)

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        yield from self._pages(self.rows, ["_id"], position, size)

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        yield from self._pages([r for r in self.rows if r["at"] >= since], ["at", "_id"], position, size)

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        yield self.rows[: most + 1]

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        return [plain(r) for r in rows]


class Shelved(TableConnector):
    id = "shelved"
    version = "1.0.0"
    SPEC_DOC = SPEC | {"connector": "shelved"}
    DOCUMENTS = True
    FAILURES = (ShelfError,)

    def probe(self, cfg: ResolvedConfig) -> None:
        with self.reach(cfg) as target:
            if target.port == 9:
                raise ShelfError("unreachable")
        if cfg.credentials["key"] != KEY:
            raise ShelfError("unauthorized")

    def find(self, cfg: ResolvedConfig) -> Discovery:
        self.probe(cfg)
        columns = (ColumnInfo("_id", "int", False, "number"), ColumnInfo("at", "date", False, "datetime"))
        return Discovery(
            (
                StreamDescriptor("orders", "orders", ("_id",), None, True, columns=columns, cursor_candidates=("at",)),
                StreamDescriptor("notes", "notes", (), None, False),
            )
        )  # fmt: skip

    @contextmanager
    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> Iterator[Opened]:
        self.probe(cfg)
        if selection.name == "notes":
            yield Opened(SHELF.notes, (), None)
        elif selection.name == "orders":
            yield Opened(SHELF.orders, ("_id",), AT if selection.cursor else None)
        else:
            raise ConnectorError("not_found")

    def reason_for(self, exc: ShelfError) -> CheckReason:
        return "unreachable" if str(exc) == "unreachable" else "unauthorized"


@contextmanager
def nearby(cfg: ResolvedConfig) -> Iterator[Target]:
    yield Target("shelf", "shelf", 0)


def touch(n: int) -> None:
    for row in SHELF.orders[:n]:
        row["at"] = T0 + timedelta(days=30)


@pytest.fixture(autouse=True)
def shelf(monkeypatch: pytest.MonkeyPatch) -> Shelf:
    fresh = Shelf()
    monkeypatch.setitem(globals(), "SHELF", fresh)
    return fresh


def fixture(**changes: Any) -> Fixture:
    base = Fixture(CFG, nearby, "orders", "at", touch, owner=CFG, wrote=lambda: SHELF.did)
    return Fixture(**{**base.__dict__, **changes})


def test_an_engine_without_sql_keeps_the_contract() -> None:
    assert contract_test.run(Shelved, fixture(), now=SYNC) == []


def test_records_keep_their_objects_and_lists() -> None:
    events = Shelved(nearby, clock=lambda: SYNC).read(CFG, [StreamSelection("orders")], {})
    batch = next(e for e in events if isinstance(e, RecordBatch))
    assert batch.records[0]["lines"] == [{"sku": "s1", "qty": 1}]
    assert batch.page is not None
    assert json.loads(batch.page.body.splitlines()[0]) == batch.records[0]


def test_what_an_engine_did_beyond_reading_is_found(shelf: Shelf) -> None:
    shelf.did += ["insert", "insert"]
    found = [(f.case, f.detail) for f in contract_test.run(Shelved, fixture(), now=SYNC)]
    assert found == [("guards", "DCS did more than read: insert")]
    for missing in ({"owner": None}, {"wrote": None}):
        shelf.orders[:] = Shelf().orders  # as they were before the suite moved some
        findings = contract_test.run(Shelved, fixture(**missing), now=SYNC)
        assert [f.case for f in findings] == ["guards"]


def test_a_nested_value_of_another_kind_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Opened, "records", lambda self, rows, counts: [plain(r) | {"who": {"weight": 1.5}} for r in rows]
    )
    findings = contract_test.run(Shelved, fixture(), now=SYNC)
    details = {(f.stream, f.detail) for f in findings if f.case == "values"}
    assert details == {
        (s, "a value is not text, a whole number, a boolean or null") for s in ("orders", "notes")
    }


def test_failures_are_reasons_and_faults_of_ours_are_not() -> None:
    engine = Shelved(nearby)
    for cfg, reason in (
        (ResolvedConfig({"path": "shelf"}, "api_key", {"key": "another-key"}), "unauthorized"),
        (ResolvedConfig({}, "api_key", {"key": KEY}), "invalid_settings"),
    ):
        assert engine.check(cfg).reason == reason
        with pytest.raises(ConnectorError) as read:
            list(engine.read(cfg, [StreamSelection("orders")], {}))
        assert read.value.reason == reason
    with pytest.raises(ConnectorError) as gone:
        list(engine.read(CFG, [StreamSelection("payments")], {}))
    assert (gone.value.reason, gone.value.stream) == ("not_found", "payments")

    class Faulty(Shelved):
        def probe(self, cfg: ResolvedConfig) -> None:
            raise KeyError("a fault of ours")

    with pytest.raises(KeyError):
        Faulty(nearby).check(CFG)


def test_the_connector_of_what_a_driver_on_the_machine_reads() -> None:
    """It describes, and connects nowhere (ADR-0180): an owner's machine signs in and reads."""
    odbc = Odbc(nearby)
    spec = odbc.spec()
    assert (odbc.id, odbc.version) == (spec["connector"], spec["version"]) == ("odbc", "1.0.0")
    assert on_the_machine(spec) and spec["database"]["networks"] == ["bridge"]
    nothing = ResolvedConfig({}, "", {})
    with pytest.raises(NotImplementedError):
        odbc.probe(nothing)
    (shipped,) = [ep for ep in entry_points(group="dcs.database_connectors") if ep.name == "odbc"]
    assert shipped.load() is Odbc


def test_an_engine_that_gives_nothing_reads_nothing() -> None:
    class Bare(TableConnector):
        SPEC_DOC = SPEC
        FAILURES = (ShelfError,)

    bare = Bare(nearby)
    for ask in (
        lambda: bare.probe(CFG),
        lambda: bare.find(CFG),
        lambda: bare.opened(CFG, StreamSelection("orders")),
        lambda: bare.reason_for(ShelfError()),
    ):
        with pytest.raises(NotImplementedError):
            ask()
