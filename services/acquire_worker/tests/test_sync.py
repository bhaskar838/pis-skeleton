"""One sync's reading (ADR-0117 §3): a check, then each stream into landing and Bronze on local disk, a failed
stream alone, nothing landed for a stream with nothing new; replayed from cassettes on dlt's retrying session."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pyarrow.parquet as pq
import pytest
import requests
from requests.adapters import BaseAdapter

from acquire_worker.sync import Progress, StoppedError, Webhook, read_events, read_source, read_stream
from acquire_worker.testing import (
    ORDERS,
    SHOP_KEY,
    START,
    Replaying,
    Shop,
    customers,
    me,
    orders,
    shop_cassette,
)
from dcs_connector_sdk.landing import read_landing
from dcs_connector_sdk.rest import format_param
from dcs_connector_sdk.state import StreamState, record_key
from dcs_connector_sdk.testing import interaction
from dcs_connector_sdk.types import (
    Event,
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamSelection,
)

CFG = ResolvedConfig({"start_date": "2026-01-01"}, "api_key", {"api_key": SHOP_KEY})


def shop(*interactions: dict[str, Any]) -> tuple[Shop, Replaying]:
    replaying = Replaying(shop_cassette(*interactions))
    return Shop(replaying(None), clock=lambda: datetime(2026, 12, 1, tzinfo=UTC)), replaying  # type: ignore[arg-type]


STREAMS = [StreamSelection("orders"), StreamSelection("customers")]


def test_each_stream_lands_its_pages_and_its_tables_named_after_them(tmp_path: Path) -> None:
    connector, replaying = shop(me(), *orders(), customers())
    reading = read_source(connector, CFG, STREAMS, {}, tmp_path, Progress())
    assert reading.check.ok and replaying.replay.unplayed() == []
    by_stream = {r.outcome.stream: r for r in reading.streams}
    o, c = by_stream["orders"], by_stream["customers"]
    assert (o.outcome.status, o.outcome.pages, o.outcome.records, o.outcome.tables) == ("read", 2, 3, 2)
    assert (c.outcome.status, c.outcome.pages, c.outcome.records, c.outcome.tables) == ("read", 1, 1, 1)
    assert [t.dataset for r in reading.streams for t in r.tables] == ["orders", "orders-lines", "customers"]
    assert o.state is not None and o.state.cursor == "2026-03-05T00:00:00Z"
    assert c.state == StreamState()  # read whole: no cursor to keep
    assert o.landing is not None and o.landing.pages == 2
    assert [p.sequence for p in read_landing(o.landing.path)] == [1, 2]
    assert o.out is not None
    rows = pq.read_table(o.out / "orders").to_pylist()
    assert [(r["id"], r["amount"], r["__dcs_source_locator"]) for r in rows] == [
        ("o1", "1200.5", "page=1,path=$[0]"),
        ("o2", "80", "page=1,path=$[1]"),
        ("o3", "15", "page=2,path=$[0]"),
    ]


def test_a_source_that_fails_its_check_reads_no_stream(tmp_path: Path) -> None:
    connector, replaying = shop(me(401), *orders())
    reading = read_source(connector, CFG, STREAMS, {}, tmp_path, Progress())
    assert (reading.check.ok, reading.check.reason, reading.streams) == (False, "unauthorized", [])
    assert [c[1] for c in replaying.replay.calls] == ["/v1/me"]


def test_a_failed_stream_leaves_nothing_and_the_others_whole(tmp_path: Path) -> None:
    broken = interaction(
        "/v1/orders", {"updated_since": START, "offset": "0", "limit": "2"}, status=503, repeat=True
    )
    connector, _ = shop(me(), broken, customers())
    reading = read_source(connector, CFG, STREAMS, {}, tmp_path, Progress())
    o, c = reading.streams
    assert (o.outcome.status, o.outcome.reason, o.landing, o.tables, o.state) == (
        "failed",
        "vendor_error",
        None,
        [],
        None,
    )
    assert c.outcome.status == "read" and [t.dataset for t in c.tables] == ["customers"]  # as in every batch


def test_a_stream_with_nothing_new_lands_nothing(tmp_path: Path) -> None:
    """The cursor is inclusive: the last record comes back, and the boundary keys leave it out."""
    last = ORDERS[2]
    state = StreamState(last["updated_at"], frozenset({record_key(last, ["id"])}))
    since = format_param(last["updated_at"], "datetime", "unix")
    connector, _ = shop(me(), *orders(since, [last]))
    reading = read_source(
        connector, CFG, [StreamSelection("orders")], {"orders": state}, tmp_path, Progress()
    )
    (read,) = reading.streams
    assert (read.outcome.status, read.outcome.pages, read.outcome.records, read.landing) == (
        "empty",
        1,
        0,
        None,
    )
    assert read.outcome.logs == {"records_read_again": 1} and read.state == state


def test_a_record_bronze_cannot_hold_fails_its_stream(tmp_path: Path) -> None:
    deep: dict[str, Any] = {"id": "x", "updated_at": "2026-02-01T00:00:00Z"}
    node = deep
    for _ in range(70):
        node["n"] = {}
        node = node["n"]
    node["v"] = 1
    connector, _ = shop(me(), *orders(records=[deep]))
    (read,) = read_source(connector, CFG, [StreamSelection("orders")], {}, tmp_path, Progress()).streams
    assert (read.outcome.status, read.outcome.reason) == ("failed", "structure_too_complex")


class Loops(BaseAdapter):
    """A vendor that redirects for ever, as requests sees it."""

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        raise requests.TooManyRedirects("too many redirects")

    def close(self) -> None:
        return None


def test_a_vendor_that_redirects_for_ever_is_a_vendor_error(tmp_path: Path) -> None:
    connector, _ = shop(me())
    connector.session.mount("https://", Loops())
    reading = read_source(connector, CFG, STREAMS, {}, tmp_path, Progress())
    assert (reading.check.ok, reading.check.reason) == (False, "vendor_error")
    read = read_stream(connector, CFG, StreamSelection("customers"), {}, tmp_path / "s", Progress())
    assert (read.outcome.status, read.outcome.reason) == ("failed", "vendor_error")


class Scripted(Shop):
    """A connector whose events are given: pages without a body, logs without a count, records without values."""

    script: ClassVar[list[Event]] = []

    def read(self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Any) -> Iterator[Event]:
        yield from self.script


def test_pages_without_a_body_and_records_without_values(tmp_path: Path) -> None:
    Scripted.script = [
        RecordBatch("customers", ({},), None),
        LogEvent("warning", "record_not_an_object", "customers"),
        StateCheckpoint("customers", StreamState()),
    ]
    read = read_stream(
        Scripted(requests.Session()), CFG, StreamSelection("customers"), {}, tmp_path, Progress()
    )
    assert (read.outcome.status, read.outcome.pages, read.outcome.records) == ("empty", 1, 1)
    assert read.outcome.logs == {"record_not_an_object": 1}


def test_a_cancelled_sync_stops_at_the_next_page(tmp_path: Path) -> None:
    progress = Progress()
    progress.stop.set()
    connector, _ = shop(me(), *orders())
    with pytest.raises(StoppedError):
        read_source(connector, CFG, STREAMS, {}, tmp_path / "a", progress)  # after the check, before a stream
    Scripted.script = [RecordBatch("customers", ({"id": "c1"},), None)]
    with pytest.raises(StoppedError):
        read_stream(
            Scripted(requests.Session()), CFG, StreamSelection("customers"), {}, tmp_path / "b", progress
        )


def test_progress_reports_names_ids_and_counts_only() -> None:
    progress = Progress("orders", 3, 120, batch_id="b2", done={"customers": "b1"})
    assert progress.details() == {
        "stream": "orders",
        "pages": 3,
        "records": 120,
        "batch_id": "b2",
        "done": {"customers": "b1"},
    }
    details = progress.details()
    progress.done["orders"] = "b2"
    assert details["done"] == {"customers": "b1"}  # a copy: the reading thread goes on


def test_each_stream_read_is_kept_at_once_and_its_files_then_go(tmp_path: Path) -> None:
    broken = interaction(
        "/v1/orders", {"updated_since": START, "offset": "0", "limit": "2"}, status=503, repeat=True
    )
    connector, _ = shop(me(), broken, customers())
    seen: list[tuple[str, str, bool]] = []

    def keep(read: Any) -> None:
        seen.append((read.outcome.stream, read.outcome.status, read.out is not None and read.out.exists()))

    reading = read_source(connector, CFG, STREAMS, {}, tmp_path, Progress(), keep=keep)
    assert seen == [
        ("customers", "read", True)
    ]  # a failed stream is not kept: the next attempt reads it again
    assert [r.outcome.status for r in reading.streams] == ["failed", "read"]
    assert not (tmp_path / "s002").exists() and (tmp_path / "s001").exists()  # kept, then its disk freed


def test_a_keep_that_fails_ends_the_reading(tmp_path: Path) -> None:
    connector, replaying = shop(me(), *orders(), customers())

    def keep(read: Any) -> None:
        raise OSError("the store is away")

    with pytest.raises(OSError):
        read_source(connector, CFG, STREAMS, {}, tmp_path, Progress(), keep=keep)
    assert "/v1/customers" not in [c[1] for c in replaying.replay.calls]  # nothing read past it


def test_a_cassette_miss_is_never_mistaken_for_the_vendors_error(tmp_path: Path) -> None:
    connector, _ = shop(me())
    with pytest.raises(AssertionError):  # CassetteMissError: a test that asks what no cassette answers fails
        read_stream(connector, CFG, StreamSelection("customers"), {}, tmp_path, Progress())


def hook(body: bytes, **records: list[dict[str, Any]]) -> Webhook:
    return Webhook(body, "application/json", records, datetime(2026, 3, 1, tzinfo=UTC))


def test_webhooks_land_each_event_as_a_page_of_every_stream_it_fills(tmp_path: Path) -> None:
    """ADR-0127: no check and no vendor; an event's body is a landing page of each stream it brings records of, and
    its records are that page's rows; a chosen stream no event fills lands nothing; no cursor moves."""
    events = [
        hook(b'{"e":1}', orders=[{"id": "o1", "amount": "5"}]),
        hook(b'{"e":2}', refunds=[{"id": "r1"}]),
        hook(b'{"e":3}', orders=[{"id": "o2"}, {"id": "o3"}], refunds=[{"id": "r2"}]),
    ]
    chosen = [StreamSelection("orders"), StreamSelection("refunds"), StreamSelection("customers")]
    reading = read_events(events, chosen, tmp_path, Progress(), parser="shop/1.0.0")
    assert reading.check.ok
    by_stream = {r.outcome.stream: r for r in reading.streams}
    o, r, c = by_stream["orders"], by_stream["refunds"], by_stream["customers"]
    assert (o.outcome.status, o.outcome.pages, o.outcome.records) == ("read", 2, 3)
    assert (r.outcome.status, r.outcome.pages, r.outcome.records) == ("read", 2, 2)
    assert (c.outcome.status, c.landing, c.tables) == ("empty", None, [])
    assert o.state is None and r.state is None
    assert o.landing is not None
    assert [(p.sequence, p.body) for p in read_landing(o.landing.path)] == [(1, b'{"e":1}'), (2, b'{"e":3}')]
    assert o.out is not None
    rows = pq.read_table(o.out / "orders").to_pylist()
    assert [(row["id"], row["__dcs_source_locator"]) for row in rows] == [
        ("o1", "page=1,path=$[0]"),
        ("o2", "page=2,path=$[0]"),
        ("o3", "page=2,path=$[1]"),
    ]


def test_webhooks_are_kept_stream_by_stream_and_stop_when_cancelled(tmp_path: Path) -> None:
    kept: list[str] = []
    events = [hook(b"{}", orders=[{"id": "o1"}])]
    chosen = [StreamSelection("orders"), StreamSelection("refunds")]
    read_events(
        events,
        chosen,
        tmp_path,
        Progress(),
        parser="shop/1.0.0",
        keep=lambda r: kept.append(r.outcome.stream),
    )
    assert kept == ["orders", "refunds"]  # an empty stream is kept too: its checkpoint says so
    stopped = Progress()
    stopped.stop.set()
    with pytest.raises(StoppedError):
        read_events(events, chosen, tmp_path / "again", stopped, parser="shop/1.0.0")
