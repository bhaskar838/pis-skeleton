"""MS Access databases (P1-T6a): every table, through mdbtools.

The parser runs mdbtools as separate programs. Here they are first stood in for by small Python scripts that print
what mdbtools 1.0 prints (recorded from the corpus files) or fail the way it fails, so every path runs on any
machine; the corpus tests then read the real Jet 4 and ACE files where mdbtools is installed (CI, the image).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats import access as access_module
from parse_worker.formats.access import (
    NULL_TEXT,
    AccessParser,
    convert,
    kind_of,
    parse_schema,
    tools_available,
)
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "access"
NL = "\n"
MDB = SniffResult("mdb", "application/x-msaccess", "mdb")
REAL = pytest.mark.skipif(
    not tools_available(), reason="mdbtools is not installed here (it is in CI and the image)"
)

# mdb-schema's Access DDL for billing.accdb (abridged to two tables), as mdbtools 1.0.0 prints it.
SCHEMA = (
    "-- ----------------------------------------------------------\n"
    "-- MDB Tools - A library for reading MS Access database files\n"
    "-- ----------------------------------------------------------\n"
    "\n"
    "-- That file uses encoding UTF-8\n"
    "\n"
    "CREATE TABLE [Customers]\n"
    " (\n"
    "\t[ID]\t\t\tLong Integer, \n"
    "\t[Name]\t\t\tText (100), \n"
    "\t[Active]\t\t\tBoolean, \n"
    "\t[Photo]\t\t\tOLE (255), \n"
    "\t[Code]\t\t\tReplication ID, \n"
    "\t[Amount]\t\t\tNumeric (18, 4), \n"
    "\t[Tag]\t\t\tBinary\n"
    ");\n"
    "\n"
    "CREATE TABLE [पार्टी खाता]\n"
    " (\n"
    "\t[नाम]\t\t\tText (255), \n"
    "\t[शेष]\t\t\tCurrency\n"
    ");\n"
)
GUID_HEX = (
    "7B36463936313946462D384238362D443031312D423432443030433034464339363446467D"  # mdbtools drops a hyphen
)
N = NULL_TEXT
EXPORTS = {
    "Customers": (
        f'1,"Asha Traders",1,"000102FF","{GUID_HEX}",12.3400,"DEADBEEF"\n'
        f"2,{N},0,{N},{N},-99999999999999.9999,{N}\n"
        f'3,"Ravi ""RK"" Kumar, Pune\nsecond line",1,"",{N},0.0001,{N}\n'
    ),
    "पार्टी खाता": '"सीता",5.0000\n',
}


def script(body: str) -> str:
    return "import sys\n" + body


def fake_tools(
    monkeypatch: pytest.MonkeyPatch,
    tables: str = "Customers\nपार्टी खाता\n",
    schema: str = SCHEMA,
    exports: dict[str, str] | None = None,
    fail: dict[str, int] | None = None,
) -> None:
    """mdbtools stood in for by Python: each program prints the given output, then exits with ``fail[name]``."""
    outputs = {"mdb-tables": {"": tables}, "mdb-schema": {"": schema}, "mdb-export": exports or EXPORTS}
    codes = fail or {}

    def command(name: str, *args: str) -> list[str]:
        table = args[-1] if name == "mdb-export" else ""
        text = outputs[name].get(table, "")
        body = f"sys.stdout.buffer.write({text.encode()!r})\nsys.stdout.flush()\nsys.exit({codes.get(name, 0)})\n"
        return [sys.executable, "-c", script(body)]

    monkeypatch.setattr(access_module, "_command", command)


def parse(tmp_path: Path, parser: AccessParser | None = None) -> list[dict[str, Any]]:
    path = tmp_path / "input"
    if not path.exists():
        path.write_bytes(b"\x00\x01\x00\x00Standard Jet DB\x00")
    return snapshot((parser or AccessParser()).parse(ParseSource(path, MDB)))


def fails(tmp_path: Path, parser: AccessParser | None = None) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, parser)
    return caught.value


# ------------------------------------------------------------------------------------------- the schema
def test_the_schema_gives_names_order_and_declared_types() -> None:
    tables = parse_schema(SCHEMA)
    assert list(tables) == ["Customers", "पार्टी खाता"]
    assert tables["Customers"] == [
        ("ID", "Long Integer"),
        ("Name", "Text (100)"),
        ("Active", "Boolean"),
        ("Photo", "OLE (255)"),
        ("Code", "Replication ID"),
        ("Amount", "Numeric (18, 4)"),
        ("Tag", "Binary"),
    ]
    assert tables["पार्टी खाता"] == [("नाम", "Text (255)"), ("शेष", "Currency")]
    assert parse_schema(SCHEMA.replace("\n", "\r\n")) == tables


def test_values_are_converted_by_declared_type() -> None:
    assert [
        kind_of(t) for t in ("Boolean", "OLE (255)", "Binary", "Replication ID", "Text (100)", "Currency")
    ] == [
        "boolean",
        "binary",
        "binary",
        "guid",
        "text",
        "text",
    ]
    assert [convert("boolean", v) for v in ("1", "0", "TRUE", "FALSE", "x", None, NULL_TEXT)] == [
        "true",
        "false",
        "true",
        "false",
        "x",
        None,
        None,
    ]
    assert convert("binary", "DEADBEEF") == "base64:3q2+7w==" and convert("binary", "") == "base64:"
    assert convert("binary", "not hex") == "not hex"
    assert convert("guid", GUID_HEX) == "{6F9619FF-8B86-D011-B42D-00C04FC964FF}"
    assert convert("guid", "7B61627D") == "{ab}"  # not a GUID: the text as it is
    assert convert("guid", "zz") == "zz" and convert("guid", "FF") == "FF"
    assert convert("text", "as is") == "as is"


# ------------------------------------------------------------------------------- the parser, tools stood in for
def test_every_table_with_typed_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch)
    customers, party = parse(tmp_path)
    assert customers["name"] == "Customers" and customers["locator"] == {"table": "Customers"}
    assert customers["source_types"][:3] == ["Long Integer", "Text (100)", "Boolean"]
    assert [list(r.values()) for r in customers["rows"]] == [
        [
            "1",
            "Asha Traders",
            "true",
            "base64:AAEC/w==",
            "{6F9619FF-8B86-D011-B42D-00C04FC964FF}",
            "12.3400",
            "base64:3q2+7w==",
            "row=1",
        ],
        ["2", None, "false", None, None, "-99999999999999.9999", None, "row=2"],
        ["3", 'Ravi "RK" Kumar, Pune\nsecond line', "true", "base64:", None, "0.0001", None, "row=3"],
    ]
    assert party["name"] == "पार्टी खाता" and party["columns"] == ["नाम", "शेष"]
    assert party["rows"] == [{"नाम": "सीता", "शेष": "5.0000", "__dcs_source_locator": "row=1"}]
    assert customers["warnings"] == party["warnings"] == []


def test_tables_without_a_schema_are_left_out_visibly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tools(monkeypatch, tables="Ghost\nCustomers\nपार्टी खाता\n")
    first, second = parse(tmp_path)
    assert first["name"] == "Customers" and first["warnings"] == [
        "1 tables could not be read and are not included"
    ]
    assert second["warnings"] == []


@pytest.mark.parametrize(
    ("tables", "schema", "reason", "detail"),
    [
        ("", SCHEMA, NO_TABLES_FOUND, "the database has no tables"),
        ("Ghost\n", SCHEMA, CORRUPT_FILE, "the tables of the Access database cannot be read"),
    ],
    ids=["no-tables", "no-schema"],
)
def test_databases_with_nothing_to_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tables: str, schema: str, reason: str, detail: str
) -> None:
    fake_tools(monkeypatch, tables=tables, schema=schema)
    err = fails(tmp_path)
    assert (err.reason, err.detail) == (reason, detail)


def test_limits_on_tables_and_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch)
    assert fails(tmp_path, AccessParser(max_tables=1)).reason == STRUCTURE_TOO_COMPLEX
    assert fails(tmp_path, AccessParser(max_columns=3)).reason == TOO_MANY_COLUMNS
    monkeypatch.setattr(access_module, "SCHEMA_LIMIT", 10)
    err = fails(tmp_path)
    assert err.reason == STRUCTURE_TOO_COMPLEX and "too large" in err.detail


@pytest.mark.parametrize("program", ["mdb-tables", "mdb-schema"])
def test_a_database_mdbtools_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    fake_tools(monkeypatch, fail={program: 1})
    err = fails(tmp_path)
    assert err.reason == CORRUPT_FILE and "protected with a password" in err.detail


def test_an_export_that_fails_part_way(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, fail={"mdb-export": 1})
    err = fails(tmp_path)
    assert (err.reason, err.detail) == (CORRUPT_FILE, "a table of the Access database is damaged")


@pytest.mark.parametrize(
    ("csv_text", "detail"),
    [
        ('1,"open quote\n', "a table of the Access database could not be read"),
        ("1,2,3\n", "row 1 of an Access table does not match its columns"),
    ],
    ids=["bad-csv", "wrong-width"],
)
def test_output_that_does_not_fit_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, csv_text: str, detail: str
) -> None:
    fake_tools(monkeypatch, tables="पार्टी खाता\n", exports={"पार्टी खाता": csv_text})
    err = fails(tmp_path)
    assert (err.reason, err.detail) == (CORRUPT_FILE, detail)


def test_large_tables_come_in_several_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = "".join(f'"p{i}",{i}.0000\n' for i in range(7))
    fake_tools(monkeypatch, tables="पार्टी खाता\n", exports={"पार्टी खाता": rows})
    monkeypatch.setattr(access_module, "MAX_BATCH_ROWS", 3)
    path = tmp_path / "input"
    path.write_bytes(b"x")
    (table,) = list(AccessParser().parse(ParseSource(path, MDB)))
    batches = list(table.batches)
    assert [b.num_rows for b in batches] == [3, 3, 1]
    assert batches[2].column(2).to_pylist() == ["row=7"]


def test_a_table_read_only_in_part_stops_its_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tools(monkeypatch, tables="पार्टी खाता\n")
    stand_in = access_module._command

    def endless_export(name: str, *args: str) -> list[str]:
        if name != "mdb-export":
            return stand_in(name, *args)
        body = "while True:\n    sys.stdout.write('\"p\",1.0000\\n' * 1000)\n"  # rows until it is stopped
        return [sys.executable, "-c", script(body)]

    monkeypatch.setattr(access_module, "_command", endless_export)
    path = tmp_path / "input"
    path.write_bytes(b"x")
    tables = AccessParser().parse(ParseSource(path, MDB))
    first = next(next(tables).batches)
    assert first.num_rows > 0
    tables.close()  # nothing raised: the abandoned export was killed, not reported as damage


def test_missing_programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_module, "tool", lambda name: None)
    assert not tools_available()
    err = fails(tmp_path)
    assert err.reason == CORRUPT_FILE and "not installed" in err.detail
    monkeypatch.setattr(access_module, "tool", lambda name: str(tmp_path / "no-such-program"))
    err = fails(tmp_path)
    assert err.reason == CORRUPT_FILE and "protected with a password" in err.detail


def test_the_programs_get_a_bare_utf8_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "never-passed-on")
    env = access_module._env()
    assert set(env) == {"PATH", "LC_ALL"} and env["LC_ALL"] == "C.UTF-8"


def test_registry_routes_access_files() -> None:
    for fmt in ("mdb", "accdb"):
        parser = default_registry().choose(SniffResult(fmt, "application/x-msaccess"))
        assert parser is not None and parser.name == "access"
    assert AccessParser().detect(SniffResult("sqlite", "application/vnd.sqlite3")) == 0.0


# --------------------------------------------------------------------------------------- real mdbtools
@REAL
def test_a_database_without_tables(tmp_path: Path) -> None:
    shutil.copyfile(CORPUS / "no_tables.mdb", tmp_path / "input")
    assert fails(tmp_path).reason == NO_TABLES_FOUND


@REAL
def test_a_damaged_database(tmp_path: Path) -> None:
    (tmp_path / "input").write_bytes((CORPUS / "billing.mdb").read_bytes()[:4096])
    assert fails(tmp_path).reason == CORRUPT_FILE


@REAL
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.glob("billing.*") if p.suffix != ".json"), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus database with the real mdbtools; compare with ``<file>.json``.
    ``DCS_UPDATE_GOLDEN=1`` rewrites the snapshots (review the diff: it is the parser's behaviour)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "access"
    local = tmp_path / "input"
    local.write_bytes(data)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))


def test_the_corpus_snapshots_exist() -> None:
    """The real-mdbtools tests above are skipped on machines without it; their snapshots must still be committed."""
    for name in ("billing.mdb", "billing.accdb"):
        snapshot_file = CORPUS / f"{name}.json"
        assert snapshot_file.is_file(), (
            f"run the Access corpus tests where mdbtools is installed: {snapshot_file}"
        )
        tables = json.loads(snapshot_file.read_text(encoding="utf-8"))
        assert [t["name"] for t in tables] == ["Customers", "Invoice Lines", "Empty", "पार्टी खाता"]
