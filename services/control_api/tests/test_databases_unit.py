"""Database sources in control-api (P5-T2a, ADR-0154) without a database: the owner's choice checked against what DCS
found, a discovery opened (or one of another release passed over), the bodies a database source takes, its schedule's
own default, what M-04 calls its connector, and waiting for a look that may outlast the request."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import TypeAdapter, ValidationError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from control_api import databases
from control_api import source_schedules as ss
from control_api.catalog_admin import _spec_rate, connector_of
from control_api.certificates_testing import authority, issue
from control_api.connectors import _misplaced, _wrong_channel, connector_out, sent_elsewhere
from control_api.databases import Found, choice_problems, opened, settings_at
from control_api.models import CatalogEntry, ConnectorVersion, Source
from control_api.schemas import (
    ApiSourceIn,
    DatabaseSourceIn,
    DatabaseTlsIn,
    DatabaseTlsOut,
    NewSource,
    SourcePatch,
    TableChoiceIn,
    TableChoiceOut,
)
from control_api.sources import choices_of, database_view, tls_view
from control_api.state import AppState, WorkflowStarter, WorkflowUnavailableError
from dcs_common.problem import ProblemError
from dcs_connector_sdk.sql.catalog import to_bytes
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.types import ColumnInfo, StreamDescriptor
from dcs_contracts.connector_spec import ConnectorSpec
from dcs_vault import Sealed, VaultError
from dcs_vault import TenantKey as VaultTenantKey

SPEC: dict[str, Any] = {
    "connector_spec_version": "2.0",
    "connector": "stonebase",
    "version": "1.0.0",
    "auth": [{"type": "basic", "fields": [{"name": "password", "title": "Password", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [],
    "rate_limit": {"strategy": "fixed", "default_rps": 10},
    "database": {
        "engine": "stonebase",
        "namespace": "schema",
        "transport": "tls",
        "networks": ["direct"],
        "snippet": {"language": "sql", "text": "CREATE USER {{user}}"},
    },
}


def version(spec: dict[str, Any]) -> ConnectorVersion:
    return ConnectorVersion(
        connector_id=spec["connector"],
        version=spec["version"],
        spec=spec,
        status="active",
        released_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def table(name: str, key: tuple[str, ...], *columns: ColumnInfo) -> StreamDescriptor:
    return StreamDescriptor(
        name=name, title=f"public.{name}", primary_key=key, cursor_field=None, supports_incremental=bool(key),
        namespace="public", table=name, columns=columns,
    )  # fmt: skip


HELD = Discovery(
    (
        table(
            "orders",
            ("id",),
            ColumnInfo("id", "INTEGER", False, "integer"),
            ColumnInfo("updated_at", "TIMESTAMP", True, "datetime"),
            ColumnInfo("note", "TEXT", True),
        ),
        table(
            "ledger",
            (),
            ColumnInfo("day", "DATE", True, "datetime"),
            ColumnInfo("no", "INTEGER", True, "integer"),
        ),
    )
)


def choice(stream: str, cursor: str | None = None, *key: str) -> TableChoiceIn:
    return TableChoiceIn(stream=stream, cursor=cursor, key=list(key))


# ------------------------------------------------------------------------------------------------- the choice
def test_a_choice_fits_what_the_database_holds() -> None:
    good = [choice("orders", "updated_at"), choice("ledger", "day", "day", "no")]
    assert choice_problems(HELD, [], good) == []
    assert choice_problems(HELD, [], [choice("orders"), choice("ledger")]) == []


@pytest.mark.parametrize(
    ("wanted", "problem"),
    [
        (choice("customers"), "/tables/0/stream: not a table DCS found in the database"),
        (choice("orders", "note"), "/tables/0/cursor: not a column changes can be read by"),
        (choice("orders", "missing"), "/tables/0/cursor: not a column changes can be read by"),
        (choice("orders", None, "note"), "/tables/0/key: the table has a key of its own"),
        (choice("ledger", "day"), "/tables/0/cursor: changes are read only from a table with a key"),
        (choice("ledger", None, "no", "week"), "/tables/0/key/1: not one of the table's columns"),
        (choice("ledger", None, "no", "no"), "/tables/0/key: a column named twice"),
    ],
)
def test_a_choice_that_does_not_fit_says_where_and_names_nothing(wanted: TableChoiceIn, problem: str) -> None:
    assert choice_problems(HELD, [], [wanted]) == [problem]


def test_a_choice_the_source_already_has_is_left_alone() -> None:
    """A table that is out of reach today does not stop another from being added; its own syncs say so."""
    before = [TableChoiceOut(stream="customers", cursor="updated_at", key=[])]
    kept = choice("customers", "updated_at")
    assert choice_problems(HELD, before, [kept, choice("orders")]) == []
    assert choice_problems(HELD, before, [choice("customers"), choice("orders")]) == [
        "/tables/0/stream: not a table DCS found in the database"
    ]


async def test_choices_need_a_look_first_and_name_a_table_once() -> None:
    state = cast(AppState, SimpleNamespace(vault=None))
    twice = [choice("orders"), choice("orders", "updated_at")]
    assert await databases.check_choices(state, Found(), [], twice) == ["/tables: a table named twice"]
    assert await databases.check_choices(state, Found(), [], []) == []
    with pytest.raises(ProblemError) as err:
        await databases.check_choices(state, Found(), [], [choice("orders")])
    assert (err.value.status, err.value.slug) == (409, "tables-not-found-yet")


# ------------------------------------------------------------------------------------------------- a discovery
class Opening:
    """A vault that opens to ``data``, or refuses."""

    def __init__(self, data: bytes | None) -> None:
        self.data = data

    async def open(self, key: Any, sealed: Any) -> bytes:
        if self.data is None:
            raise VaultError("no")
        return self.data


def sealed_found() -> Found:
    now = datetime.now(UTC)
    return Found(now, now, None, Sealed(b"c", b"n", "a"), VaultTenantKey("t_x", "arn", b"w"))


async def test_a_discovery_opens_or_is_passed_over() -> None:
    def names(d: Discovery) -> list[str]:
        return [t.name for t in d.tables]

    data, _ = to_bytes(HELD)
    state = cast(AppState, SimpleNamespace(vault=Opening(data)))
    assert await opened(state, sealed_found(), names) == ["orders", "ledger"]
    assert await opened(state, Found(), names) is None
    # one an earlier release wrote another way: the owner looks again
    older = cast(AppState, SimpleNamespace(vault=Opening(b"another format")))
    assert await opened(older, sealed_found(), names) is None
    for vault in (Opening(None), None):  # not opened: said, never taken for an empty database
        with pytest.raises(ProblemError) as err:
            await opened(cast(AppState, SimpleNamespace(vault=vault)), sealed_found(), names)
        assert (err.value.status, err.value.slug) == (502, "tables-unreadable")


def test_when_a_sources_settings_changed() -> None:
    assert settings_at(None) is None and settings_at({"tables": []}) is None
    at = datetime(2026, 12, 24, 9, tzinfo=UTC)
    assert settings_at({databases.SETTINGS_AT: at.isoformat()}) == at


# ------------------------------------------------------------------------------------------------- the bodies
def test_a_new_source_is_an_apis_or_a_databases() -> None:
    reads: TypeAdapter[ApiSourceIn | DatabaseSourceIn] = TypeAdapter(NewSource)
    body = {"channel": "database", "connector": "stonebase", "name": " Shop  floor ", "auth_type": "basic"}
    found = reads.validate_python(body)
    assert isinstance(found, DatabaseSourceIn) and found.name == "Shop floor"
    assert isinstance(reads.validate_python(body | {"channel": "api"}), ApiSourceIn)
    for bad in ({"streams": ["orders"]}, {"tables": []}, {"channel": "upload"}, {"name": "  "}):
        with pytest.raises(ValidationError):
            reads.validate_python(body | bad)


def test_what_a_patch_may_change_follows_the_channel() -> None:
    def misplaced(body: SourcePatch, channel: str, adapter: str | None = None) -> list[str]:
        return _misplaced(Source(channel=channel, config={"adapter": adapter} if adapter else {}), body)

    tables = SourcePatch(tables=[choice("orders")], credentials={"password": "x"})
    assert tables.configures and misplaced(tables, "database") == []
    assert misplaced(tables, "api") == ["/tables: only a database source has tables"]
    assert misplaced(SourcePatch(streams=["orders"]), "database") == [
        "/streams: only an API source has streams"
    ]
    # of what a paired computer reads, a database has tables; its password stays on the computer (ADR-0178)
    assert misplaced(SourcePatch(tables=[choice("orders")]), "bridge", "sql") == []
    assert misplaced(tables, "bridge", "sql") == [
        "/credentials: only an API or a database source has credentials"
    ]
    assert misplaced(SourcePatch(tables=[choice("orders")]), "bridge", "tally") == [
        "/tables: only a database source has tables"
    ]
    assert misplaced(SourcePatch(schedule={"kind": "off"}, settings={}), "upload") == [  # type: ignore[arg-type]
        "/settings: only an API or a database source has settings",
        "/schedule: only a source that syncs has a schedule",
    ]
    for bad in (
        [{"stream": "orders", "cursor": ""}],
        [{"stream": "orders", "key": [f"k{i}" for i in range(33)]}],
        [{"stream": "orders", "full": True}],
        [{"stream": f"t{i}"} for i in range(201)],
    ):
        with pytest.raises(ValidationError):
            SourcePatch.model_validate({"tables": bad})


def test_a_connector_drives_sources_of_its_own_channel() -> None:
    database = cast(ConnectorSpec, SPEC)
    api = cast(ConnectorSpec, {k: v for k, v in SPEC.items() if k != "database"})
    assert _wrong_channel(database, "database") == [] and _wrong_channel(api, "api") == []
    assert _wrong_channel(database, "api") == [
        "/connector: a database's connector, which only a database source uses"
    ]
    assert _wrong_channel(api, "database") == ["/connector: not a database's connector"]


# ------------------------------------------------------------------------------------------------- what is shown
def test_a_database_sources_view_holds_no_credential() -> None:
    at = datetime(2026, 12, 24, tzinfo=UTC)
    source = Source(
        id=uuid.uuid4(),
        catalog_id="stonebase",
        channel="database",
        config={
            "auth_type": "basic",
            "settings": {"host": "db.example"},
            "tables": [{"stream": "orders", "cursor": "updated_at", "key": []}, {"stream": "ledger"}],
            databases.SETTINGS_AT: at.isoformat(),
        },
    )
    shown = database_view(source, {source.id: at}, {}).model_dump()
    assert shown == {
        "connector": "stonebase",
        "auth_type": "basic",
        "settings": {"host": "db.example"},
        "tables": [
            {"stream": "orders", "cursor": "updated_at", "key": []},
            {"stream": "ledger", "cursor": None, "key": []},
        ],
        "tls": {"mode": "public", "check_name": True, "certificates": []},
        "ssh": None,
        "credential": True,
        "credential_updated_at": at,
        "public_key": None,
    }
    assert choices_of(None) == []
    assert database_view(source, {}, {}).credential is False


def test_a_view_shows_the_certificates_a_server_is_trusted_by() -> None:
    ca, server = authority(), issue("stone-01")

    def shown(tls: dict[str, Any]) -> DatabaseTlsOut:
        return tls_view({"tls": tls})

    own = shown({"mode": "ca", "certificate": ca.pem, "check_name": False})
    assert (own.mode, own.check_name, [c.sha256 for c in own.certificates]) == ("ca", False, [ca.sha256])
    pinned = shown({"mode": "pinned", "certificate": server.pem})
    assert (pinned.mode, pinned.check_name) == ("pinned", False)
    assert [(c.subject, c.self_signed) for c in pinned.certificates] == [("stone-01", True)]


@pytest.mark.parametrize(
    ("sent", "problem"),
    [
        ({"mode": "none"}, "public"),  # there is no way to ask for no TLS
        ({"mode": "ca"}, "a certificate goes with ca and pinned"),
        ({"mode": "public", "certificate": "x"}, "a certificate goes with ca and pinned"),
        ({"mode": "pinned", "certificate": "x", "check_name": False}, "check_name goes with ca only"),
        ({"mode": "ca", "certificate": "x" * 65_537}, "at most 65536"),
        ({"mode": "ca", "certificate": "x", "insecure": True}, "Extra inputs"),
    ],
)
def test_a_servers_trust_is_asked_for_in_three_ways_only(sent: dict[str, Any], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        DatabaseTlsIn.model_validate(sent)


def test_the_credential_held_is_not_sent_to_another_host() -> None:
    spec = cast(ConnectorSpec, {**SPEC, "hosts": ["host"]})
    before = {"host": "db.example", "port": 5432, "database": "shop"}
    for same in ({"port": 6432}, {"database": "shop_2027"}, {"host": "DB.example."}):
        assert sent_elsewhere(spec, before, before | same) == []
    for other in ({"host": "db.example.org"}, {"host": ""}):
        assert sent_elsewhere(spec, before, before | other) == [
            "/settings/host: type the credential again too: DCS would send it to another host"
        ]
    assert sent_elsewhere(cast(ConnectorSpec, SPEC | {"hosts": []}), before, {"host": "x"}) == []


def test_s04_draws_its_form_from_the_connector() -> None:
    out = connector_out(version(SPEC), addresses=["13.232.10.20"])
    assert out.streams == [] and out.database is not None
    assert out.database.model_dump() == {
        "engine": "stonebase",
        "namespace": "schema",
        "transport": "tls",
        "networks": ["direct"],
        "addresses": ["13.232.10.20"],
        "snippet": {"language": "sql", "text": "CREATE USER {{user}}", "help": None},
    }


def test_m04_calls_an_engine_by_its_own_connector() -> None:
    def entry(id_: str, engine: str | None, connector: str | None = None) -> CatalogEntry:
        channels = {"api": {}} | ({"database": {"engine": engine}} if engine else {})
        return CatalogEntry(id=id_, connector_id=connector, spec={"channels": channels})

    assert connector_of(entry("stonebase", "stonebase")) == "stonebase"
    assert (
        connector_of(entry("matomo", "mysql")) is None
    )  # keeps its data in an engine, and is not that engine
    assert connector_of(entry("analytics", "bigquery", "analytics")) == "analytics"
    assert connector_of(entry("tally", None)) is None
    assert _spec_rate([version(SPEC)]) is None  # read a table at a time, never by a rate


# ------------------------------------------------------------------------------------------------- its schedule
def test_a_database_syncs_every_six_hours_unless_its_owner_says_otherwise() -> None:
    policy = ss.Policy()
    source = str(uuid.uuid4())
    assert ss.plan(source, "database", "active", None, policy).every_minutes == 360
    assert ss.plan(source, "database", "active", {"every_minutes": 120}, policy).every_minutes == 120
    assert ss.plan(source, "api", "active", None, policy).every_minutes == 60
    schedule, fresh = ss.view(
        Source(channel="database", status="active", schedule=None, last_sync_at=None),
        policy,
        datetime.now(UTC),
    )
    assert (schedule.every_minutes, schedule.default_minutes, fresh.slo_minutes) == (360, 360, 720)


# ------------------------------------------------------------------------------------------------- waiting for a look
class Handle:
    def __init__(self, answer: Any, after: float = 0.0) -> None:
        self.answer, self.after, self.cancelled = answer, after, False

    async def result(self) -> Any:
        try:
            await asyncio.sleep(self.after)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Temporal:
    def __init__(self, handle: Handle | Exception) -> None:
        self.handle, self.asked = handle, dict[str, Any]()

    async def start_workflow(self, workflow: str, arg: Any, **kwargs: Any) -> Handle:
        self.asked = kwargs
        if isinstance(self.handle, Exception):
            raise self.handle
        return self.handle


async def join(client: Temporal, wait: float = 5.0) -> Any:
    starter = WorkflowStarter(cast(Any, None))
    starter._client = cast(Any, client)
    return await starter.join(
        "LookWorkflow", None, workflow_id="wf:look", task_queue="q", result_type=str,
        wait=timedelta(seconds=wait), execution_timeout=timedelta(minutes=12),
    )  # fmt: skip


async def test_a_look_is_joined_and_waited_for_only_so_long() -> None:
    client = Temporal(Handle("found"))
    assert await join(client) == "found"
    assert client.asked["id_conflict_policy"] == WorkflowIDConflictPolicy.USE_EXISTING  # one look at a time
    assert client.asked["id_reuse_policy"] == WorkflowIDReusePolicy.ALLOW_DUPLICATE  # and another after it
    slow = Handle("found", after=30)
    assert await join(Temporal(slow), wait=0.01) is None
    await asyncio.sleep(0)
    assert slow.cancelled  # the waiting ends; nothing asks Temporal to end the look


async def test_a_look_that_fails_or_never_starts_is_unavailable() -> None:
    from temporalio.client import WorkflowFailureError

    for client in (
        Temporal(Handle(WorkflowFailureError(cause=RuntimeError("no")))),
        Temporal(RuntimeError("temporal is down")),
    ):
        with pytest.raises(WorkflowUnavailableError):
            await join(client)
