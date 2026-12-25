"""The SQL Server connector without a server of Microsoft's (ADR-0186): its spec, how it signs in, what a session starts
with, how the catalog's rows are read, what the server is sent and the reasons it gives. ``test_gate.py`` holds the way
to the server; ``test_mssql_db.py`` runs against a real one."""

from __future__ import annotations

import struct
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pyodbc
import pytest
from sqlalchemy import Column, MetaData, Table, bindparam, select
from sqlalchemy.exc import DBAPIError, NoSuchTableError, OperationalError, ProgrammingError
from tds_server import Rows, serving

from dcs_connector_mssql import SqlServer
from dcs_connector_mssql import catalog as catalog_module
from dcs_connector_mssql.catalog import READ_AS, Declared, declared, iso
from dcs_connector_mssql.connector import Dialect, braced, sign_in_name
from dcs_connector_mssql.gate import RedirectedError
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.sql.discovery import cursor_kind
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import is_database

CFG = ResolvedConfig(
    {"host": "db.example.com", "port": 1433, "database": "Shop"},
    "basic",
    {"user": "dcs_reader", "password": "it's};{a password"},
)


DIALECT = Dialect()  # type: ignore[no-untyped-call]


def unreachable(cfg: ResolvedConfig) -> Any:  # pragma: no cover - never entered here
    raise AssertionError("no test here reaches a server")


def mssql(**limits: Any) -> SqlServer:
    return SqlServer(unreachable, limits=Limits(**limits))


def tunnelled(port: int, host: str = "db.internal", **limits: Any) -> SqlServer:
    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target(host, "127.0.0.1", port, Tls("none"))

    return SqlServer(there, limits=Limits(**{"connect_timeout_s": 5, "statement_timeout_s": 5, **limits}))


# ------------------------------------------------------------------------------------------------- the spec


def test_the_spec_is_a_database_whose_tables_are_in_schemas() -> None:
    spec = mssql().spec()
    assert is_database(spec)
    block = spec["database"]
    assert (block["engine"], block["namespace"], block["default_namespaces"]) == ("mssql", "schema", ["dbo"])
    assert "db_datareader" in block["snippet"]["text"] and "db_owner" not in block["snippet"]["text"]


def test_settings_and_credentials_are_checked() -> None:
    assert mssql().settings_errors(CFG) == []
    wrong = ResolvedConfig({"host": "db.example.com", "port": 0}, "basic", {"user": "a"})
    assert mssql().settings_errors(wrong) == [
        "/: required",  # the database
        "/port: minimum",
        "/credentials/password: required",
    ]


# ------------------------------------------------------------------------------------------------- signing in


@pytest.mark.parametrize(
    ("user", "host", "name"),
    [
        ("dcs", "db.example.com", "dcs"),
        ("dcs", "Corner-Shop.database.windows.net", "dcs@Corner-Shop"),  # Azure's gateway serves many servers
        ("dcs@corner-shop", "corner-shop.database.windows.net", "dcs@corner-shop"),
        ("dcs", "corner-shop.sql.azuresynapse.net", "dcs@corner-shop"),
        (
            "dcs",
            "corner-shop.0a1b2c.database.windows.net",
            "dcs",
        ),  # a managed instance: one server, one address
        ("dcs", "corner-shop.database.windows.net.example.com", "dcs"),
    ],
)
def test_azure_is_told_which_server_a_sign_in_is_for(user: str, host: str, name: str) -> None:
    assert sign_in_name(user, host) == name
    with serving(lambda *_: Rows([("n", int)], [(1,)])) as (port, asked):
        cfg = ResolvedConfig(CFG.settings, "basic", {"user": user, "password": "x"})
        assert tunnelled(port, host).check(cfg).ok
    assert asked.logins[0]["user"] == name


def test_a_connection_string_holds_what_it_was_given_and_nothing_more() -> None:
    target = Target("db.example.com", "93.184.216.34", 1433, Tls())
    said = mssql().connection_string(CFG, target, 40001)
    assert said == (
        "DRIVER={ODBC Driver 18 for SQL Server};SERVER={tcp:127.0.0.1,40001};DATABASE={Shop};UID={dcs_reader};"
        "PWD={it's}};{a password};APP={dcs};WSID={dcs};Encrypt={no};ConnectRetryCount={0}"
    )
    assert braced("x};SERVER=evil.example;") == "{x}};SERVER=evil.example;}"


def test_a_session_begins_with_its_settings_and_ends_undone() -> None:
    with (
        serving(lambda *_: Rows([("n", int)], [(1,)])) as (port, asked),
        tunnelled(port, statement_timeout_s=20, lock_timeout_s=3, max_value_bytes=1000).session(CFG) as conn,
    ):
        conn.execute(select(bindparam("one", 1).label("one")))
    (login,) = asked.logins
    assert (login["user"], login["password"], login["database"]) == (
        "dcs_reader",
        "it's};{a password",
        "Shop",
    )
    assert (login["machine"], login["app"]) == ("dcs", "dcs")  # and nothing of DCS's own machine
    said = [text for text, _ in asked.statements if "sp_datatype_info" not in text]
    assert said == [
        "SET LOCK_TIMEOUT 3000; SET DEADLOCK_PRIORITY LOW; SET TRANSACTION ISOLATION LEVEL READ COMMITTED; "
        "SET TEXTSIZE 2004",
        "SELECT @P1 AS one",  # none of the questions SQLAlchemy would begin with
    ]
    assert asked.transactions == ["begin", "rollback"]


def test_a_session_that_is_over_leaves_the_owners_server() -> None:
    """The driver would else keep the connection for the next one that is the same."""
    with serving(lambda *_: Rows([("n", int)], [(1,)])) as (port, asked):
        connector = tunnelled(port)
        for sessions in (1, 2):
            assert connector.check(CFG).ok
            assert connector._gate is not None
            connector._gate._thread.join(5)
            until = time.monotonic() + 5
            while asked.left < sessions and time.monotonic() < until:
                time.sleep(0.01)
            assert (asked.connections, asked.left) == (sessions, sessions)


def test_a_session_whose_settings_are_refused_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with serving() as (port, asked):
        connector = tunnelled(port, lock_timeout_s=3)
        target = Target("db.internal", "127.0.0.1", port, Tls("none"))
        monkeypatch.setattr("dcs_connector_mssql.connector.pyodbc.connect", refusing := Refusing())
        with pytest.raises(pyodbc.Error):
            connector.dbapi_connect(CFG, target)
        assert refusing.closed and connector._gate is not None and not connector._gate._thread.is_alive()
    assert asked.logins == []


class Refusing:
    """What ``pyodbc.connect`` is and gives here: a connection whose server refuses its settings."""

    closed = False
    timeout = 0
    autocommit = True

    def __call__(self, *_: Any, **__: Any) -> Refusing:
        return self

    def setdecoding(self, *_: Any, **__: Any) -> None: ...

    @contextmanager
    def cursor(self) -> Iterator[Refusing]:
        yield self

    def execute(self, statement: str) -> None:
        raise pyodbc.ProgrammingError("42000", "[42000] no (1) (SQLExecDirectW)")

    def close(self) -> None:
        self.closed = True


# ------------------------------------------------------------------------------------------------- the catalog


def row(**values: Any) -> SimpleNamespace:
    return SimpleNamespace(**values)


def field(table: str, name: str, kind: str, place: int, **more: Any) -> Any:
    known = {
        "foreign_": 0, "bytes_": 4, "digits": 10, "scale": 0, "sorted_by": None, "nullable": False, "secret": None,
        "own": None, "made": 0,
    }  # fmt: skip
    return row(**{"name": table, "field": name, "kind": kind, "place": place, **known, **more})


def index(table: str, name: str, column: str, place: int = 1, unique: int = 1, first: bool = False) -> Any:
    return row(name=table, index_name=name, field=column, place=place, unique_=unique, first_=first)


class Database:
    """A connection to a database whose catalog holds these rows."""

    def __init__(self, newer: tuple[str, ...] = tuple(catalog_module.NEWER), **rows: list[Any]) -> None:
        self.info: dict[str, Any] = {}
        self.asked: list[tuple[str, Any]] = []
        self.newer, self.rows = newer, rows

    def execute(self, statement: Any, params: Any = None) -> Any:
        said = str(statement)
        if said == catalog_module.KNOWN:
            return SimpleNamespace(scalars=lambda: list(self.newer))
        if said == catalog_module.SPACES:
            return SimpleNamespace(scalars=lambda: ["dbo", "sales"])
        starts = {name: getattr(catalog_module, name).split("{")[0] for name in ("TABLES", "COLUMNS")}
        starts |= {name: getattr(catalog_module, name) for name in ("INDEXES", "LINKS")}
        name = next(q for q, start in starts.items() if said.startswith(start))
        self.asked.append((name, params))
        if name == "COLUMNS":
            assert all((f"c.{newer} AS" in said) == (newer in self.newer) for newer in catalog_module.NEWER)
        return list(self.rows.get(name, []))


def shop() -> Any:
    latin = "SQL_Latin1_General_CP1_CI_AS"
    return Database(
        TABLES=[
            row(name="Orders", seen=0, estimated=1200),
            row(name="Order Lines", seen=0, estimated=None),
            row(name="BigOrders", seen=1, estimated=None),
        ],
        COLUMNS=[
            field("Orders", "Note", "nvarchar", 3, bytes_=80, sorted_by=latin, nullable=True),
            field("Orders", "Id", "int", 1),
            field("Orders", "Region", "varchar", 2, bytes_=8, sorted_by=latin),
            field("Orders", "Version", "timestamp", 4, bytes_=8),
            field("Orders", "Card", "varbinary", 5, bytes_=64, secret=1),  # Always Encrypted
            field("Orders", "Meaning", "vector", 6),
            field("Orders", "Spot", "None", 7, foreign_=1),
            field("Orders", "Kept", "datetime2", 8, scale=7, made=1),
            field("Orders", "graph_id", "bigint", 9, own=1),
            field("Orders", "Unseen", None, 10),  # of a type of the owner's own code, which a reader is not shown
            field("Order Lines", "Line", "int", 1),
            field("Order Lines", "Any", "sql_variant", 2),
            field("SomeLog", "Id", "int", 1),
        ],
        INDEXES=[
            index("Orders", "PK_Orders", "Region", 2, first=True),
            index("Orders", "PK_Orders", "Id", 1, first=True),
            index("Orders", "ByNote", "Note", unique=0),
            index("Order Lines", "OneEach", "Line"),
            index("Order Lines", "ByAny", "Any"),
        ],
        LINKS=[
            row(name="Order Lines", link_name="ToOrder", field="Line", other_schema=None, other_table="Orders",
                other_field="Id", place=1),
            row(name="Order Lines", link_name="ToPlace", field="Line", other_schema="geo", other_table="Places",
                other_field="Id", place=1),
        ],
    )  # fmt: skip


def test_a_schemas_tables_keys_and_links_come_from_its_catalog() -> None:
    conn, connector = shop(), mssql()
    assert connector.namespaces(conn, CFG) == ["dbo", "sales"]
    found = connector.catalogue(conn)
    assert connector.catalogue(conn) is found
    assert (found.get_table_names("dbo"), found.get_view_names("dbo")) == (
        ["Order Lines", "Orders"],
        ["BigOrders"],
    )
    assert connector.estimates(conn, "dbo") == {("dbo", "Orders"): 1200}
    columns = found.get_multi_columns("dbo")
    assert [(c["name"], str(c["type"]), c["nullable"]) for c in columns[("dbo", "Orders")]] == [
        ("Id", "int", False),
        ("Region", "varchar(8)", False),
        ("Note", "nvarchar(40)", True),
        ("Version", "rowversion", False),
        ("Kept", "datetime2(7)", False),
    ]
    assert found.get_multi_pk_constraint("dbo")[("dbo", "Orders")]["constrained_columns"] == ["Id", "Region"]
    links = found.get_multi_foreign_keys("dbo")[("dbo", "Order Lines")]
    assert [(link["referred_schema"], link["referred_table"]) for link in links] == [
        (None, "Orders"),
        ("geo", "Places"),
    ]
    assert connector.hints(conn, "dbo").moved_by_engine == {"Orders": frozenset({"Version", "Kept"})}
    assert sorted(name for name, _ in conn.asked) == ["COLUMNS", "INDEXES", "LINKS", "TABLES"]
    assert {params["space"] for _, params in conn.asked} == {"dbo"}
    found.get_table_names("sales")
    assert conn.asked[-1] == ("TABLES", {"space": "sales"})


def test_a_table_is_built_by_what_holds_its_rows_apart() -> None:
    conn = shop()
    table = mssql().reflect(conn, "dbo", "Order Lines")
    assert not table.primary_key.columns
    # a sql_variant is read as text: two of its values could be one, and none keeps the server's order
    assert [(i.name, i.unique) for i in table.indexes] == [("OneEach", True)]
    assert all(params == {"name": "Order Lines", "space": "dbo"} for _, params in conn.asked)
    text = str(select(table.c.Line).compile(dialect=DIALECT))
    assert text.replace("\n", "") == "SELECT [dbo].[Order Lines].[Line] FROM [dbo].[Order Lines]"
    with pytest.raises(NoSuchTableError):
        mssql().reflect(shop(), "dbo", "Payments")


def test_an_older_server_is_asked_what_it_knows() -> None:
    old: Any = Database(newer=("graph_type",), COLUMNS=[field("Orders", "Id", "int", 1)])
    for _ in range(2):
        mssql().catalogue(old).of("dbo").fields()
        mssql().catalogue(old).of("sales").fields()
    assert [name for name, _ in old.asked] == ["COLUMNS", "COLUMNS"]


LATIN = "Latin1_General_100_CI_AS_SC_UTF8"


@pytest.mark.parametrize(
    ("told", "words", "kind"),
    [
        ({"kind": "bigint"}, "bigint", "integer"),
        ({"kind": "bit"}, "bit", None),
        ({"kind": "decimal", "digits": 14, "scale": 2}, "decimal(14,2)", "number"),
        ({"kind": "money"}, "money", "number"),
        ({"kind": "real"}, "real", "number"),
        ({"kind": "date"}, "date", "datetime"),
        ({"kind": "datetime"}, "datetime", "datetime"),
        ({"kind": "datetime2", "scale": 7}, "datetime2(7)", "datetime"),
        ({"kind": "datetimeoffset", "scale": 3}, "datetimeoffset(3)", "datetime"),
        ({"kind": "time", "scale": 0}, "time(0)", None),
        ({"kind": "varchar", "bytes_": 40, "sorted_by": LATIN}, "varchar(40)", None),
        ({"kind": "varchar", "bytes_": -1, "sorted_by": LATIN}, "varchar(max)", None),
        ({"kind": "nchar", "bytes_": 40, "sorted_by": LATIN}, "nchar(20)", None),
        ({"kind": "nvarchar", "bytes_": -1, "sorted_by": LATIN}, "nvarchar(max)", None),
        ({"kind": "varbinary", "bytes_": 16}, "varbinary(16)", "string"),
        ({"kind": "timestamp", "bytes_": 8}, "rowversion", "string"),
        ({"kind": "uniqueidentifier"}, "uniqueidentifier", None),
        ({"kind": "xml"}, "xml", None),
        ({"kind": "hierarchyid"}, "hierarchyid", None),
    ],
)
def test_a_declared_type_says_whether_it_can_be_a_cursor(
    told: dict[str, Any], words: str, kind: str | None
) -> None:
    found = declared(field("T", "C", place=1, **told))
    assert found is not None and (str(found), cursor_kind(found)) == (words, kind)


# ------------------------------------------------------------------------------------------------- values


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("2026-03-02T09:30:00.1200000", "2026-03-02T09:30:00.120000"),
        ("2026-03-02T09:30:00.123", "2026-03-02T09:30:00.123000"),
        ("2026-03-02T09:30:00", "2026-03-02T09:30:00"),
        ("2026-03-02T09:30:00.0000000+05:30", "2026-03-02T09:30:00+05:30"),
        ("2026-03-02T09:30:00.1234567", "2026-03-02T09:30:00.1234567"),
        ("09:30:00.0000001", "09:30:00.0000001"),
    ],
)
def test_a_moment_is_written_as_python_writes_one(sent: str, kept: str) -> None:
    assert iso(sent) == kept


@pytest.mark.parametrize(
    ("kind", "sent", "kept"),
    [
        ("datetime", "2026-03-02T09:30:00.123", "2026-03-02T09:30:00.123000"),
        ("time", "09:30:00.0000000", "09:30:00"),
        ("real", struct.unpack("<f", struct.pack("<f", 0.1))[0], 0.1),
        ("money", Decimal("12.5000"), Decimal("12.5000")),
        ("nvarchar", "as it is", "as it is"),
    ],
)
def test_values_are_what_the_server_holds(kind: str, sent: Any, kept: Any) -> None:
    read = Declared(kind, kind).result_processor(None, None) or (lambda value: value)
    assert read(sent) == kept and type(read(sent)) is type(kept)
    assert read(None) is None


@pytest.mark.parametrize(
    ("kind", "asked"),
    [
        ("int", "t.at"),
        ("varchar", "t.at"),
        ("datetime", "CONVERT(varchar(34), t.at, 126)"),
        ("datetimeoffset", "CONVERT(varchar(34), t.at, 126)"),
        ("time", "CONVERT(varchar(16), t.at)"),
        ("hierarchyid", "CONVERT(nvarchar(max), t.at)"),
        ("json", "CONVERT(nvarchar(max), t.at)"),
    ],
)
def test_what_the_driver_would_cut_or_not_know_is_asked_for_as_text(kind: str, asked: str) -> None:
    column: Column[Any] = Column("at", Declared(kind, kind))
    Table("t", MetaData(), column)
    text = str(select(column).compile(dialect=DIALECT))
    assert text.split(" AS at")[0].split(" \nFROM")[0] == f"SELECT {asked}"


def test_a_value_of_any_type_is_written_by_its_own() -> None:
    column: Column[Any] = Column("v", Declared("sql_variant", "sql_variant"))
    Table("t", MetaData(), column)
    text = str(select(column).compile(dialect=DIALECT))
    assert "CASE SQL_VARIANT_PROPERTY(t.v, 'BaseType')" in text
    assert "WHEN 'binary' THEN N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), t.v), 2)" in text
    assert "WHEN 'datetime' THEN CONVERT(nvarchar(max), CONVERT(datetime, t.v), 126)" in text
    assert "ELSE CONVERT(nvarchar(max), t.v) END" in text


MOMENT = datetime(2026, 3, 2, 9, 30, 0, 500000)  # noqa: DTZ001


@pytest.mark.parametrize(
    ("words", "kind", "value", "bound", "asked"),
    [
        ("int", "int", 7, 7, "CONVERT(int, @P1)"),
        ("decimal(14,2)", "decimal", Decimal("-12.50"), Decimal("-12.50"), "CONVERT(decimal(14,2), @P1)"),
        ("date", "date", date(2026, 3, 2), date(2026, 3, 2), "CONVERT(date, @P1)"),
        ("datetime", "datetime", MOMENT, "2026-03-02T09:30:00.500", "CONVERT(datetime, @P1)"),
        ("smalldatetime", "smalldatetime", MOMENT, "2026-03-02T09:30:00", "CONVERT(smalldatetime, @P1)"),
        ("datetime2(7)", "datetime2", MOMENT, "2026-03-02T09:30:00.500000", "CONVERT(datetime2(7), @P1)"),
        # as fine as the server keeps it, when a page ended there, and as its old types take it
        ("datetime", "datetime", "2026-03-02T09:30:00.123000", "2026-03-02T09:30:00.123", "CONVERT(datetime, @P1)"),
        ("smalldatetime", "smalldatetime", "2026-03-02T09:30:00.500000", "2026-03-02T09:30:00",
         "CONVERT(smalldatetime, @P1)"),
        ("datetime2(7)", "datetime2", "2026-03-02T09:30:00.1234567", "2026-03-02T09:30:00.1234567",
         "CONVERT(datetime2(7), @P1)"),
        ("datetimeoffset(7)", "datetimeoffset", MOMENT.replace(tzinfo=UTC), "2026-03-02T09:30:00.500000+00:00",
         "CONVERT(datetimeoffset(7), @P1)"),
        ("nvarchar(20)", "nvarchar", "मुंबई", "मुंबई", "CONVERT(nvarchar(20), @P1)"),
        ("varchar(20)", "varchar", "Pune", "Pune",
         "CONVERT(varchar(20), @P1 COLLATE Latin1_General_100_CI_AS_SC_UTF8)"),
        ("uniqueidentifier", "uniqueidentifier", "6F9619FF-8B86-D011-B42D-00C04FC964FF",
         "6F9619FF-8B86-D011-B42D-00C04FC964FF", "CONVERT(uniqueidentifier, @P1)"),
        ("rowversion", "timestamp", bytes(7) + b"\x2a", bytes(7) + b"\x2a", "CONVERT(binary(8), @P1)"),
    ],
)  # fmt: skip
def test_a_position_goes_back_to_the_server_as_the_columns_own_type(
    words: str, kind: str, value: Any, bound: Any, asked: str
) -> None:
    """By Microsoft's driver, to a server that says what it was asked."""
    column: Column[Any] = Column("at", Declared(words, kind, LATIN if kind == "varchar" else None))
    Table("t", MetaData(), column)
    with (
        serving(lambda *_: Rows([("at", str)], [])) as (port, heard),
        tunnelled(port).session(CFG) as conn,
    ):
        conn.execute(select(column).where(column > value)).all()
    said, values = heard.statements[-1]
    assert said.endswith(f"t.at > {asked}") and values == (bound,)


def test_a_missing_value_stays_missing() -> None:
    for kind in READ_AS:
        process = Declared(kind, kind).bind_processor(DIALECT)
        assert process is None or process(None) is None


def test_a_collation_that_is_no_name_is_not_repeated() -> None:
    found = declared(field("T", "C", "varchar", 1, bytes_=8, sorted_by="x; DROP TABLE t"))
    assert found is not None and found.sorted_by is None


def test_only_changes_no_transaction_can_still_overtake_are_read() -> None:
    moved, plain = Column("v", Declared("rowversion", "timestamp")), Column("n", Declared("int", "int"))
    Table("t", MetaData(), moved, plain)
    under_way = bytes(6) + b"\x07\xd1"
    with (
        serving(lambda *_: Rows([("", bytes)], [(under_way,)])) as (port, asked),
        tunnelled(port).session(CFG) as conn,
    ):
        assert mssql().upper_bound(conn, plain) is None
        bound = mssql().upper_bound(conn, moved)
        assert bound is not None
        conn.execute(select(moved).where(bound)).all()
    first, then = asked.statements[-2:]
    assert first[0].startswith("SELECT MIN_ACTIVE_ROWVERSION()")  # before the rows: a statement of its own
    assert then[0].endswith("WHERE t.v < CONVERT(binary(8), @P1)") and then[1] == (under_way,)


# ------------------------------------------------------------------------------------------------- reasons


def wrapped(orig: BaseException, statement: str | None = "SELECT 1") -> DBAPIError:
    return OperationalError(statement, {}, orig)


def said(state: str, *numbers: int, words: str = "words with a value (229) in them") -> pyodbc.Error:
    """An error as this driver and pyodbc write one: each message, its number, and after the first the function."""
    texts = [
        f"[{state}] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]{words} ({n})" for n in numbers
    ]
    return pyodbc.Error(state, "; ".join([f"{texts[0]} (SQLExecDirectW)", *texts[1:]]))


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (said("28000", 18456), "unauthorized"),
        (said("28000", 18488), "unauthorized"),
        (said("42000", 4060, 18456), "not_found"),
        (said("28000", 18456, 4060), "not_found"),
        (said("42S02", 208), "not_found"),
        (said("42000", 229), "forbidden"),
        (said("42000", 40615), "forbidden"),
        (said("42000", 1222), "timed_out"),
        (said("40001", 1205), "timed_out"),
        (said("42000", 10928), "rate_limited"),
        (said("HY000", 40613), "unreachable"),
        (said("HYT00", 0), "timed_out"),
        (said("08S01", 10054), "unreachable"),
        (said("HY000", 22), "version_unsupported"),
        (said("42000", 102), "vendor_error"),  # and not what the words spoke of
        (pyodbc.Error(), "vendor_error"),
        (pyodbc.Error("HY000"), "vendor_error"),
    ],
)
def test_reasons_come_from_the_servers_number(error: pyodbc.Error, reason: str) -> None:
    assert mssql().reason_for(wrapped(error)) == reason


def test_a_connection_the_gate_ended_says_why() -> None:
    lost = pyodbc.OperationalError("08S01", "[08S01] Communication link failure (0) (SQLExecDirectW)")
    lost.__cause__ = RedirectedError()
    assert mssql().reason_for(wrapped(lost)) == "redirected"


def test_other_errors_fall_back_to_the_sdks_reasons() -> None:
    assert mssql().reason_for(ProgrammingError("SELECT 1", {}, ValueError("x"))) == "vendor_error"
