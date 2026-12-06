"""SQL Server backups without a server (P1-T5b, ADR-0035): which backup set is restored, the size checks that send a
database to the concierge queue, the statements sent to SQL Server, how its errors are told apart and how values
come back as text."""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path
from typing import Any

import pyodbc
import pytest

from parse_worker.contracts import (
    CORRUPT_FILE,
    DATABASE_TOO_LARGE,
    ENCRYPTED_FILE,
    RESTORE_MSSQL_TASK_QUEUE,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.pipeline import route_decision
from parse_worker.sniff import MIME, BytesSource, sniff
from restore_runner import mssql
from restore_runner.mssql import (
    GIB,
    MIB,
    Column,
    MssqlParser,
    MsTable,
    bacpac_data_bytes,
    build_tables,
    check_bacpac,
    check_files,
    declared_type,
    error_numbers,
    float_text,
    mssql_table_names,
    new_password,
    odbc,
    pick_backup_set,
    quote_name,
    quote_str,
    restore_error,
    restore_statement,
    select_statement,
    value_expr,
)
from restore_runner.mssql_registry import registry

BACPAC = SniffResult("bacpac", MIME["bacpac"], "bacpac", None)
BAK = SniffResult("mssql-bak", MIME["mssql-bak"], "bak", None)


def bacpac(entries: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return out.getvalue()


# ================================================================================================== helpers
def test_names_and_strings_are_quoted_for_t_sql() -> None:
    assert quote_name("we]ird") == "[we]]ird]"
    assert quote_name("orders") == "[orders]"
    assert quote_str("O'Brien") == "N'O''Brien'"
    assert quote_str("नमस्ते") == "N'नमस्ते'"


def test_each_job_gets_strong_passwords_safe_in_a_connection_string() -> None:
    first, second = new_password(), new_password()
    assert first != second and len(first) >= 32
    assert (
        any(c.isupper() for c in first)
        and any(c.islower() for c in first)
        and any(c.isdigit() for c in first)
    )
    assert "PWD={" + first + "}" in odbc("restorer", first, "restore")
    assert "SERVER=127.0.0.1,1433;DATABASE=restore;UID=restorer" in odbc("restorer", first, "restore")
    with pytest.raises(ValueError, match="unexpected character"):
        odbc("sa", "a}b")


@pytest.mark.parametrize(
    ("value", "single", "text"),
    [
        (0.1, False, "0.1"),
        (123456789.0, False, "123456789"),
        (1e20, False, "1e+20"),
        (-0.0, False, "-0"),
        (-12.5, False, "-12.5"),
        (struct.unpack("f", struct.pack("f", 0.1))[0], True, "0.1"),
        (16777216.0, True, "16777216"),
        (struct.unpack("f", struct.pack("f", 3.4028234663852886e38))[0], True, "3.4028235e+38"),
    ],
)
def test_floats_come_back_in_their_shortest_exact_form(value: float, single: bool, text: str) -> None:
    assert float_text(value, single=single) == text
    if single:
        assert struct.unpack("f", struct.pack("f", float(text)))[0] == value
    else:
        assert float(text) == value


# ============================================================================================== backup sets
def header(position: int, kind: int = 1, **extra: Any) -> dict[str, Any]:
    return {"Position": position, "BackupType": kind, "EncryptorType": None, "KeyAlgorithm": None, **extra}


def test_the_newest_full_backup_set_is_restored() -> None:
    assert pick_backup_set([header(1), header(2, kind=2), header(3), header(4, kind=5)])["Position"] == 3


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ([], CORRUPT_FILE),
        ([header(1, kind=2)], UNSUPPORTED_FORMAT),  # a transaction log backup alone
        ([header(1, kind=5)], UNSUPPORTED_FORMAT),  # a differential alone
        ([header(1, EncryptorType="CERTIFICATE", KeyAlgorithm="aes_256")], ENCRYPTED_FILE),
    ],
)
def test_backups_that_cannot_be_restored_alone_are_refused(
    headers: list[dict[str, Any]], reason: str
) -> None:
    with pytest.raises(ParseError) as caught:
        pick_backup_set(headers)
    assert caught.value.reason == reason


def files(*sizes: tuple[str, int]) -> list[dict[str, Any]]:
    return [{"LogicalName": f"f{n}", "Type": kind, "Size": size} for n, (kind, size) in enumerate(sizes)]


def test_a_database_that_fits_passes_its_size_checks() -> None:
    # 50 GB of data files exactly, a large log: Express counts data files only
    check_files(files(("D", 40 * GIB), ("D", 10 * GIB), ("L", 60 * GIB)), 200 * GIB, 64 * GIB)
    check_files(files(("D", 8 * MIB), ("L", 8 * MIB)), 2 * GIB, None)


@pytest.mark.parametrize(
    ("sizes", "free", "limit", "message"),
    [
        (
            (("D", 50 * GIB + 1), ("L", MIB)),
            500 * GIB,
            None,
            "SQL Server Express restores databases of up to 50 GB",
        ),
        ((("D", 10 * GIB), ("L", 30 * GIB)), 40 * GIB, None, "the restore sandbox has 40.0 GB free"),
        ((("D", 10 * GIB), ("L", 70 * GIB)), 500 * GIB, 64 * GIB, "writes files of up to 64.0 GB"),
    ],
)
def test_databases_too_large_go_to_the_concierge_queue(
    sizes: tuple[tuple[str, int], ...], free: int, limit: int | None, message: str
) -> None:
    with pytest.raises(ParseError) as caught:
        check_files(files(*sizes), free, limit)
    assert caught.value.reason == DATABASE_TOO_LARGE
    assert message in caught.value.detail


def test_every_file_is_restored_into_the_job_directory_under_our_own_names() -> None:
    target = Path("/scratch/job/db/files")
    statement = restore_statement(
        Path("/scratch/job/input"),
        3,
        [
            {"LogicalName": "Shop", "Type": "D"},
            {"LogicalName": "Shop's index", "Type": "D"},
            {"LogicalName": "Shop_log", "Type": "L"},
            {"LogicalName": "Memory", "Type": "S"},
        ],
        target,
    )
    assert statement.startswith("RESTORE DATABASE [restore] FROM DISK = N'")
    assert "WITH FILE = 3, MOVE N'Shop' TO N'" in statement
    assert "MOVE N'Shop''s index' TO N'" in statement  # the backup's own names, quoted
    assert statement.endswith(", RECOVERY")
    for name in ("file1.mdf", "file2.ndf", "file3.ldf", "file4'"):
        assert name in statement.replace("\\", "/")


# =================================================================================================== errors
def test_sql_server_error_numbers_are_read_from_the_driver_error() -> None:
    exc = pyodbc.Error(
        "42000",
        "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]The database was backed up on a server "
        "running version 18.00. That version is incompatible with this server. (3169) (SQLExecDirectW); "
        "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]RESTORE DATABASE is terminating "
        "abnormally. (3013)",
    )
    assert error_numbers(exc) == [3169, 3013]


@pytest.mark.parametrize(
    ("numbers", "reason", "detail"),
    [
        ([1827, 3013], DATABASE_TOO_LARGE, "up to 50 GB"),
        ([3257, 3013], DATABASE_TOO_LARGE, "up to 50 GB"),
        ([33111, 3013], ENCRYPTED_FILE, "encrypted"),
        ([3279, 3013], ENCRYPTED_FILE, "encrypted"),
        ([3169, 3013], UNSUPPORTED_FORMAT, "newer SQL Server"),
        ([3132, 3013], UNSUPPORTED_FORMAT, "striped"),
        ([5591, 3013], UNSUPPORTED_FORMAT, "FILESTREAM"),
        ([3241, 3013], CORRUPT_FILE, "(error 3241)"),
        ([3013], CORRUPT_FILE, "the restore failed"),
        ([], CORRUPT_FILE, "the restore failed"),
    ],
)
def test_restore_failures_are_told_apart_by_error_number(
    numbers: list[int], reason: str, detail: str
) -> None:
    error = restore_error(numbers)
    assert (error.reason, detail in error.detail) == (reason, True)


def test_a_bacpac_that_will_not_import_goes_to_the_concierge_queue_by_default() -> None:
    assert restore_error([12345], default=UNSUPPORTED_FORMAT).reason == UNSUPPORTED_FORMAT
    assert restore_error([1105], default=UNSUPPORTED_FORMAT).reason == DATABASE_TOO_LARGE


# =================================================================================================== bacpac
def test_a_bacpacs_table_data_is_measured_in_its_zip_directory(tmp_path: Path) -> None:
    path = tmp_path / "input"
    path.write_bytes(
        bacpac(
            {
                "model.xml": b"<DataSchemaModel/>",
                "Origin.xml": b"<DacOrigin/>",
                "Data/dbo.customers/TableData-000-00000.BCP": b"x" * 1000,
                "Data/sales.orders/TableData-000-00000.BCP": b"y" * 500,
            }
        )
    )
    assert bacpac_data_bytes(path) == 1500
    path.write_bytes(bacpac({"Origin.xml": b"<o/>"}))
    with pytest.raises(ParseError) as caught:
        bacpac_data_bytes(path)
    assert caught.value.reason == CORRUPT_FILE
    path.write_bytes(b"not a zip at all")
    with pytest.raises(ParseError) as caught:
        bacpac_data_bytes(path)
    assert caught.value.reason == CORRUPT_FILE


def test_a_bacpac_too_large_is_refused_before_the_server_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_bacpac(GIB, 10 * GIB)
    for data, free in ((50 * 1024 * MIB + 1, 500 * GIB), (5 * GIB, 10 * GIB)):
        with pytest.raises(ParseError) as caught:
            check_bacpac(data, free)
        assert caught.value.reason == DATABASE_TOO_LARGE
    monkeypatch.setattr(mssql, "EXPRESS_MAX_DATA_MB", 0)
    monkeypatch.setattr(mssql.SqlServer, "start", lambda self: pytest.fail("the server must not start"))
    path = tmp_path / "input"
    path.write_bytes(bacpac({"model.xml": b"<m/>", "Origin.xml": b"<o/>", "Data/dbo.t/1.BCP": b"x"}))
    with pytest.raises(ParseError) as caught:
        list(MssqlParser().parse(ParseSource(path, BACPAC)))
    assert caught.value.reason == DATABASE_TOO_LARGE


# =================================================================================================== tables
def catalog_row(
    table: str,
    column: str,
    base: str,
    *,
    schema: str = "dbo",
    object_id: int = 1,
    user: str | None = None,
    type_schema: str = "sys",
    assembly: bool = False,
    length: int = 4,
    precision: int = 10,
    scale: int = 0,
    computed: bool = False,
    persisted: bool = False,
) -> tuple[Any, ...]:
    return (
        schema,
        table,
        object_id,
        column,
        base,
        user or base,
        type_schema,
        assembly,
        length,
        precision,
        scale,
        computed,
        persisted,
    )


def test_catalog_rows_become_tables_without_their_unpersisted_computed_columns() -> None:
    tables = build_tables(
        [
            catalog_row("customers", "id", "int"),
            catalog_row("customers", "name", "nvarchar", length=100),
            catalog_row("customers", "total", "decimal", computed=True),
            catalog_row(
                "customers", "total_p", "decimal", precision=14, scale=2, computed=True, persisted=True
            ),
            catalog_row("customers", "spot", "geography", user="geography", assembly=True, length=-1),
            catalog_row("customers", "money", "varbinary", user="Money", type_schema="app", assembly=True),
            catalog_row("orders", "id", "bigint", schema="sales", object_id=2),
        ]
    )
    customers, orders = tables
    assert (customers.schema, customers.name, customers.skipped) == ("dbo", "customers", 1)
    assert [c.name for c in customers.columns] == ["id", "name", "total_p", "spot", "money"]
    assert [c.declared for c in customers.columns] == [
        "int",
        "nvarchar(50)",
        "decimal(14,2)",
        "geography",
        "app.Money",
    ]
    assert [c.clr for c in customers.columns] == [False, False, False, False, True]
    assert (orders.schema, orders.name, orders.skipped) == ("sales", "orders", 0)
    assert mssql_table_names(tables) == ["customers", "sales.orders"]


@pytest.mark.parametrize(
    ("base", "length", "precision", "scale", "declared"),
    [
        ("varchar", 20, 0, 0, "varchar(20)"),
        ("varchar", -1, 0, 0, "varchar(max)"),
        ("nchar", 10, 0, 0, "nchar(5)"),
        ("nvarchar", -1, 0, 0, "nvarchar(max)"),
        ("varbinary", 16, 0, 0, "varbinary(16)"),
        ("numeric", 9, 12, 4, "numeric(12,4)"),
        ("datetime2", 8, 27, 7, "datetime2(7)"),
        ("time", 5, 12, 3, "time(3)"),
        ("float", 8, 53, 0, "float"),
        ("uniqueidentifier", 16, 0, 0, "uniqueidentifier"),
    ],
)
def test_declared_types_keep_their_length_and_precision(
    base: str, length: int, precision: int, scale: int, declared: str
) -> None:
    assert declared_type(base, length, precision, scale) == declared


@pytest.mark.parametrize(
    ("column", "expression"),
    [
        (Column("n", "nvarchar", "nvarchar(10)"), "CONVERT(nvarchar(max), [n])"),
        (Column("d", "decimal", "decimal(9,2)"), "CONVERT(nvarchar(max), [d])"),
        (Column("f", "float", "float"), "[f]"),
        (Column("r", "real", "real"), "[r]"),
        (Column("m", "money", "money"), "CONVERT(nvarchar(max), [m], 2)"),
        (Column("dt", "date", "date"), "CONVERT(nvarchar(max), [dt], 23)"),
        (Column("ts", "datetime2", "datetime2(7)"), "CONVERT(nvarchar(max), [ts], 126)"),
        (Column("o", "datetimeoffset", "datetimeoffset(7)"), "CONVERT(nvarchar(max), [o], 126)"),
        (
            Column("b", "varbinary", "varbinary(max)"),
            "N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), [b]), 2)",
        ),
        (
            Column("v", "timestamp", "timestamp"),
            "N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), [v]), 2)",
        ),
        (Column("g", "geography", "geography"), "[g].AsTextZM()"),
        (Column("h", "hierarchyid", "hierarchyid"), "[h].ToString()"),
        (
            Column("u", "varbinary", "app.Money", clr=True),
            "N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), [u]), 2)",
        ),
        (Column("j", "json", "json"), "CONVERT(nvarchar(max), [j])"),
    ],
)
def test_each_value_comes_back_as_the_servers_own_text(column: Column, expression: str) -> None:
    assert value_expr(column) == expression


def test_a_variant_is_converted_by_the_type_it_holds() -> None:
    expression = value_expr(Column("x", "sql_variant", "sql_variant"))
    assert expression.startswith("CASE SQL_VARIANT_PROPERTY([x], 'BaseType') ")
    assert (
        "WHEN 'varbinary' THEN N'0x' + CONVERT(nvarchar(max), CONVERT(varbinary(max), [x]), 2)" in expression
    )


def test_hostile_table_and_column_names_stay_names() -> None:
    table = MsTable("we]ird", "t]; DROP TABLE x; --", [Column("a]b", "int", "int")])
    assert (
        select_statement(table)
        == "SELECT CONVERT(nvarchar(max), [a]]b]) FROM [we]]ird].[t]]; DROP TABLE x; --]"
    )


# ================================================================================================== routing
def test_sql_server_backups_route_to_the_restore_mssql_queue() -> None:
    main = default_registry()
    zipped = bacpac({"model.xml": b"<m/>", "Origin.xml": b"<o/>", "Data/dbo.t/1.BCP": b"x"})
    for data, ext in ((b"TAPE\x00\x00\x00\x00" + bytes(range(256)) * 4, ".bak"), (zipped, ".bacpac")):
        route = route_decision(sniff(BytesSource(data), ext), main)
        assert (route.parser, route.queue) == ("mssql", RESTORE_MSSQL_TASK_QUEUE)
    with pytest.raises(ParseError):  # the main sandbox never restores
        list(main.get("mssql").parse(ParseSource(Path("x"), BAK)))
    assert registry().names == ["mssql"]
    assert MssqlParser().detect(BAK) == 0.9 and MssqlParser().detect(BACPAC) == 0.9
