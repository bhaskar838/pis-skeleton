"""The nightly live run (P4-T11, ADR-0149): counts only, never a value or a credential; no account, no call."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator, Mapping
from typing import Any, ClassVar

from dcs_connector_sdk import live
from dcs_connector_sdk.drive import DriveConnector, Pick, RemoteFile
from dcs_connector_sdk.rest import ConnectorError, RestConnector, RestStream
from dcs_connector_sdk.sql.base import TableConnector
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    CheckResult,
    Event,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
)

SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "fake",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "Key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    "streams": [
        {"name": "items", "title": "Items", "primary_key": ["id"], "cursor_field": None, "default": True},
        {"name": "extra", "title": "Extra", "primary_key": ["id"], "cursor_field": None, "default": False},
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "burst": 10, "scope": "credential"},
}
SECRET = "live-secret-value"
CONFIG = json.dumps({"auth_type": "api_key", "settings": {}, "credentials": {"api_key": SECRET}})


class Fake(RestConnector):
    id = "fake"
    version = "1.0.0"
    BASE_URL = "https://api.fake.test"
    START_SETTING = None
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/me", {})
    SPEC_DOC = SPEC
    STREAMS: ClassVar[Mapping[str, RestStream]] = {
        "items": RestStream("/items", "items", "single_page"),
        "extra": RestStream("/extra", "items", "single_page"),
    }
    answer: ClassVar[str | None] = None
    failing: ClassVar[bool] = False

    def auth(self, cfg: ResolvedConfig) -> None:
        return None

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        return CheckResult(self.answer is None, self.answer)  # type: ignore[arg-type]

    def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
        if self.failing:
            raise ConnectorError("forbidden", stream="items")
        yield StateCheckpoint("other", StreamState())
        yield RecordBatch("items", ({"id": "a", "name": SECRET},), None)
        yield RecordBatch("items", ({"id": "b"},), None)


def run(*argv: str, env: Mapping[str, str] | None = None, cls: Any = Fake) -> tuple[int, str]:
    out = io.StringIO()
    code = live.main(
        list(argv), env if env is not None else {}, out, lambda name: cls if name == "fake" else None
    )
    return code, out.getvalue()


def test_a_connector_without_an_account_is_skipped_and_calls_nothing() -> None:
    assert run("fake") == (0, "fake: no live account; skipped\n")


def test_a_live_run_reports_counts_never_values() -> None:
    code, text = run("fake", env={live.ENV: CONFIG})
    assert code == 0
    assert (
        text == "check: ok\nitems: 1 records on the first page\n"
    )  # the default stream only, its first page
    assert SECRET not in text


def test_a_refused_check_or_stream_fails_the_run() -> None:
    class Refused(Fake):
        answer = "unauthorized"

    class Failing(Fake):
        failing = True

    assert run("fake", env={live.ENV: CONFIG}, cls=Refused) == (1, "check: unauthorized\n")
    assert run("fake", env={live.ENV: CONFIG}, cls=Failing) == (1, "check: ok\nitems: forbidden\n")


def test_bad_arguments_and_an_unreadable_config_never_echo_it() -> None:
    assert run()[0] == 2 and run("a", "b")[0] == 2
    assert run("nobody") == (2, "nobody: no such connector\n")
    for raw in (
        "[1]",
        "{",
        json.dumps({"auth_type": 1}),
        json.dumps({"auth_type": "x", "credentials": {"k": 1}}),
    ):
        code, text = run("fake", env={live.ENV: raw})
        assert (code, text) == (2, "fake: the live config cannot be read\n") and raw not in text


def test_a_drive_reports_each_picks_version_not_its_name() -> None:
    class Drive(DriveConnector):
        id = "fake"
        version = "1.0.0"
        BASE_URL = "https://drive.fake.test"
        CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/me", {})
        SPEC_DOC: ClassVar[dict[str, Any]] = {
            **SPEC,
            "auth": [{"type": "oauth2", "provider": "google"}],
            "streams": [{**SPEC["streams"][0], "name": "files", "title": "Picked files"}],
        }

        def check(self, cfg: ResolvedConfig) -> CheckResult:
            return CheckResult(True)

        def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
            if pick.id == "gone":
                raise ConnectorError("not_found", stream="files")
            return RemoteFile(pick.id, pick.name, "v1", 10 if pick.id == "a" else None, None)

    picks = [{"id": "a", "name": "secret-name.csv"}, {"id": "b", "name": "b"}, {"id": "gone", "name": "g"}]
    raw = json.dumps(
        {"auth_type": "oauth2", "settings": {"files": picks}, "credentials": {"access_token": "t"}}
    )
    code, text = run("fake", env={live.ENV: raw}, cls=Drive)
    assert code == 1
    assert text == "check: ok\npick 1: a version and a size\npick 2: a version\npick 3: not_found\n"
    assert "secret-name" not in text


def table(name: str, *cursors: str, key: tuple[str, ...] = ("id",)) -> StreamDescriptor:
    return StreamDescriptor(name, name, key, None, bool(cursors), cursor_candidates=cursors)


class Stock(Warehouse):
    """A warehouse of four tables: one syncs, one is large and has no key, one cannot be read, one is one too many."""

    id = "fake"
    version = "1.0.0"
    answer: ClassVar[str | None] = None
    lost: ClassVar[bool] = False
    asked: ClassVar[list[tuple[str, str | None, StreamState | None]]] = []

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        assert (self.limits.page_rows, self.session.trust_env) == (100, False)
        return CheckResult(self.answer is None, self.answer)  # type: ignore[arg-type]

    def discover(self, cfg: ResolvedConfig) -> list[StreamDescriptor]:
        if self.lost:
            raise ConnectorError("forbidden")
        return [table("logs", key=()), table("secret-table"), table("orders", "moved", "made"), table("more")]

    def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
        (chosen,) = streams
        self.asked.append((chosen.name, chosen.cursor, state.get(chosen.name)))
        if chosen.name == "logs":
            raise ConnectorError("table_too_large", stream="logs")
        if chosen.name == "secret-table":
            raise ConnectorError("cost_limit", stream="secret-table")
        for _ in range(1 if state else 2):
            yield RecordBatch(chosen.name, ({"id": SECRET}, {"id": "b"}), None)
        yield StateCheckpoint(chosen.name, StreamState("b"))


def test_a_warehouses_tables_are_read_twice_and_never_named() -> None:
    Stock.asked.clear()
    code, text = run("fake", env={live.ENV: CONFIG}, cls=Stock)
    assert code == 1  # the third table's reason; the second's is a guard of our own
    assert text == (
        "check: ok\ndiscover: 4 tables\ntable 1: 4 records, then 2\ntable 2: table_too_large\ntable 3: cost_limit\n"
    )
    assert Stock.asked[:2] == [("orders", "moved", None), ("orders", "moved", StreamState("b"))]


def test_a_warehouse_that_lets_nobody_in_or_shows_nothing_fails_the_run() -> None:
    class Refused(Stock):
        answer = "unauthorized"

    class Lost(Stock):
        lost = True

    assert run("fake", env={live.ENV: CONFIG}, cls=Refused) == (1, "check: unauthorized\n")
    assert run("fake", env={live.ENV: CONFIG}, cls=Lost) == (1, "check: ok\ndiscover: forbidden\n")


def test_the_connectors_are_found_by_their_entry_points(monkeypatch: Any) -> None:
    class EntryPoint:
        def __init__(self, name: str, cls: type) -> None:
            self.name, self.load = name, lambda: cls

    shipped = {
        "dcs.connectors": [EntryPoint("fake", Fake)],
        "dcs.database_connectors": [EntryPoint("stock", Stock), EntryPoint("engine", TableConnector)],
    }
    monkeypatch.setattr(live, "entry_points", lambda group: shipped[group])
    assert (live.connector_class("fake"), live.connector_class("stock")) == (Fake, Stock)
    assert live.connector_class("engine") is live.connector_class("other") is None  # no vendor to call


def test_a_stream_without_a_page_counts_none() -> None:
    class Quiet(Fake):
        def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
            yield StateCheckpoint("items", StreamState())

    assert run("fake", env={live.ENV: CONFIG}, cls=Quiet) == (
        0,
        "check: ok\nitems: 0 records on the first page\n",
    )
