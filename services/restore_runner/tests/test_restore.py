"""The restore runner without a database server (P1-T5a, ADR-0034): which dialect a dump is, how exported rows are
read back, how tables are named, and a SQLite dump replayed into a new file."""

from __future__ import annotations

from pathlib import Path

import pytest

from parse_worker.contracts import RESTORE_TASK_QUEUE, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats.base import SOURCE_LOCATOR as LOC
from parse_worker.pipeline import route_decision
from parse_worker.sniff import MIME, BytesSource, sniff
from parse_worker.testing import snapshot
from restore_runner.dialect import MSSQL, MYSQL, POSTGRES, POSTGRES_ARCHIVE, SQLITE, dialect
from restore_runner.engines import Table, copy_text_row, hex_row
from restore_runner.parser import RestoreParser, failed_warning, replay_sqlite, table_names
from restore_runner.registry import registry

SQL = SniffResult("sql", MIME["sql"], "sql", None)


# ================================================================================================== dialect
@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"PGDMP\x01\x10\x00\x04\x08\x01\x01", POSTGRES_ARCHIVE),
        (b"--\n-- PostgreSQL database dump\n--\nSET statement_timeout = 0;\n", POSTGRES),
        (b"CREATE TABLE public.t (id serial);\nCOPY public.t (id) FROM stdin;\n1\n\\.\n", POSTGRES),
        (b"-- MySQL dump 10.13  Distrib 8.0.40\n/*!40101 SET NAMES utf8mb4 */;\n", MYSQL),
        (b"/*M!999999\\- enable the sandbox mode */ \n-- MariaDB dump 10.19\n", MYSQL),
        (b"CREATE TABLE `items` (`id` int) ENGINE=InnoDB;\nINSERT INTO `items` VALUES (1);\n", MYSQL),
        (b"PRAGMA foreign_keys=OFF;\nBEGIN TRANSACTION;\nCREATE TABLE t(a);\nCOMMIT;\n", SQLITE),
        (b"SET ANSI_NULLS ON\nGO\nCREATE TABLE [dbo].[Items]([Id] [int] NOT NULL)\nGO\n", MSSQL),
        (
            b"CREATE TABLE items (id integer, name varchar(20));\nINSERT INTO items VALUES (1, 'a');\n",
            POSTGRES,
        ),
        (b"", POSTGRES),
    ],
)
def test_the_dialect_of_a_dump(head: bytes, expected: str) -> None:
    assert dialect(head) == expected


# ================================================================================================= rows back
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (b"1\tAsha Rao\t-12345.67\n", ["1", "Asha Rao", "-12345.67"]),
        (b"2\t\\N\t\n", ["2", None, ""]),
        (b"Ravi\\tKumar\tLine\\nbreak\tback\\\\slash\n", ["Ravi\tKumar", "Line\nbreak", "back\\slash"]),
        (b"\\\\x0102\t\\x41\\101\t\\r\\b\\f\\v\n", ["\\x0102", "AA", "\r\b\f\v"]),
        ("café\n".encode(), ["café"]),
    ],
)
def test_postgres_copy_text_rows(line: bytes, expected: list[str | None]) -> None:
    assert copy_text_row(line) == expected


def test_mariadb_hex_rows() -> None:
    line = b"31\t" + "Café\tTab".encode().hex().upper().encode() + b"\tNULL\t\t00FF\n"
    assert hex_row(line, [False, False, False, False, True]) == ["1", "Café\tTab", None, "", "0x00FF"]
    assert hex_row(b"4E554C4C\n", [False]) == ["NULL"]  # the word, not a null


def test_table_names() -> None:
    def table(database: str, schema: str, name: str) -> Table:
        return Table(database, schema, name, ["a"], ["text"])

    pg = [table("restore", "public", "customers"), table("restore", "sales", "orders")]
    assert table_names(pg, schemas=True) == ["customers", "sales.orders"]
    pg.append(table("erp", "public", "ledger"))
    assert table_names(pg, schemas=True) == ["restore.customers", "restore.sales.orders", "erp.ledger"]
    my = [table("shop", "shop", "items")]
    assert table_names(my, schemas=False) == ["items"]
    my.append(table("restore", "restore", "notes"))
    assert table_names(my, schemas=False) == ["shop.items", "restore.notes"]


# ================================================================================================== SQLite
SQLITE_DUMP = """PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;
CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT, price REAL);
INSERT INTO items VALUES(1,'Tea',12.5);
INSERT INTO items VALUES(2,'Line
break',NULL); INSERT INTO items VALUES(3,'two on a line',0);
INSERT INTO nowhere VALUES(1);
ATTACH DATABASE 'elsewhere.db' AS other;
CREATE TRIGGER t AFTER INSERT ON items BEGIN SELECT 1; END;
COMMIT;
"""


def test_a_sqlite_dump_is_replayed_into_a_new_file(tmp_path: Path) -> None:
    dump = tmp_path / "input"
    dump.write_bytes(SQLITE_DUMP.encode())
    assert replay_sqlite(dump, tmp_path / "out.sqlite") == 2  # the missing table, the ATTACH
    assert not (tmp_path / "elsewhere.db").exists()


def test_a_sqlite_dump_through_the_parser(tmp_path: Path) -> None:
    dump = tmp_path / "input"
    dump.write_bytes(SQLITE_DUMP.encode())
    tables = snapshot(RestoreParser().parse(ParseSource(dump, SQL)))
    assert [t["name"] for t in tables] == ["items", "sqlite_schema"]
    items = tables[0]
    assert [{k: v for k, v in r.items() if v is not None} for r in items["rows"]] == [
        {"id": "1", "name": "Tea", "price": "12.5", LOC: "rowid=1"},
        {"id": "2", "name": "Line\nbreak", LOC: "rowid=2"},
        {"id": "3", "name": "two on a line", "price": "0", LOC: "rowid=3"},
    ]
    assert items["warnings"][-1] == failed_warning(2)


def test_a_sql_server_script_is_refused_here(tmp_path: Path) -> None:
    dump = tmp_path / "input"
    dump.write_bytes(b"SET ANSI_NULLS ON\nGO\nCREATE TABLE [dbo].[Items]([Id] [int])\nGO\n")
    with pytest.raises(ParseError) as caught:
        list(RestoreParser().parse(ParseSource(dump, SQL)))
    assert caught.value.reason == UNSUPPORTED_FORMAT


# ================================================================================================== routing
def test_dumps_route_to_the_restore_queue() -> None:
    main = default_registry()
    for data, ext in (
        (b"-- MySQL dump 10.13\nCREATE TABLE `t` (`a` int);\n", ".sql"),
        (b"PGDMP\x01\x10\x00", ".dump"),
    ):
        route = route_decision(sniff(BytesSource(data), ext), main)
        assert (route.parser, route.queue) == ("restore", RESTORE_TASK_QUEUE)
    with pytest.raises(ParseError):  # the main sandbox never restores
        list(main.get("restore").parse(ParseSource(Path("x"), SQL)))
    assert registry().names == ["restore"]
