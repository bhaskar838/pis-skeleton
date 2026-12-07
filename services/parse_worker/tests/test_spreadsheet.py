"""Spreadsheet parser (P1-T4b): values, islands, header rows, merged ranges, formulas, every format, the corpus."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
from openpyxl import Workbook
from python_calamine import CalamineError, PasswordError, SheetVisibleEnum

from parse_worker.contracts import CORRUPT_FILE, ENCRYPTED_FILE, SHEET_TOO_LARGE, SniffResult
from parse_worker.formats import (
    ParseError,
    ParseSource,
    biff,
    default_registry,
    ooxml,
    parse_to_bronze,
    spreadsheet,
)
from parse_worker.formats.spreadsheet import (
    LOOSE,
    SpreadsheetParser,
    cell_ref,
    cell_text,
    duration_text,
    header_names,
    islands,
    value_kind,
    visibility,
)
from parse_worker.sniff import MACROS, MIME, BytesSource, extension_of, sniff
from parse_worker.testing import (
    Sheet,
    XlsError,
    make_ods,
    make_xls,
    set_formula_results,
    share_formulas,
    snapshot,
)

CORPUS = Path(__file__).parent / "corpus" / "spreadsheet"
NL = chr(10)


def sniffed(fmt: str = "xlsx", *flags: str) -> SniffResult:
    return SniffResult(fmt, MIME[fmt], f".{fmt}", None, list(flags))


def parse(
    path: Path, fmt: str = "xlsx", *flags: str, parser: SpreadsheetParser | None = None
) -> list[dict[str, Any]]:
    return snapshot((parser or SpreadsheetParser()).parse(ParseSource(path, sniffed(fmt, *flags))))


def save(wb: Workbook, tmp_path: Path, name: str = "book.xlsx") -> Path:
    path = tmp_path / name
    wb.save(path)
    return path


def tables(path: Path, fmt: str = "xlsx", *flags: str) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in parse(path, fmt, *flags)}


def values(table: dict[str, Any]) -> list[list[str | None]]:
    return [[row[c] for c in table["columns"]] for row in table["rows"]]


def locators(table: dict[str, Any]) -> list[str]:
    return [row["__dcs_source_locator"] for row in table["rows"]]


def book(*rows: list[Any], title: str = "Data") -> Workbook:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = title
    for row in rows:
        ws.append(row)
    return wb


# ---------------------------------------------------------------------------------------------------- values
@pytest.mark.parametrize(
    ("value", "text"),
    [
        (dt.timedelta(hours=36), "PT36H"),
        (dt.timedelta(hours=1, minutes=30), "PT1H30M"),
        (dt.timedelta(minutes=1, seconds=5, microseconds=250_000), "PT1M5.25S"),
        (dt.timedelta(seconds=0.5), "PT0.5S"),
        (dt.timedelta(0), "PT0S"),
        (-dt.timedelta(hours=2), "-PT2H"),
    ],
)
def test_durations_are_iso_8601(value: dt.timedelta, text: str) -> None:
    assert duration_text(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("", None),
        (None, None),
        ("  ", "  "),  # whitespace was received: it stays
        ("North", "North"),
        (12.0, "12"),
        (-3.0, "-3"),
        (12.5, "12.5"),
        (0.1, "0.1"),
        (1e20, "1e+20"),  # past 2**53 a whole float is not an exact integer
        (float("nan"), "NaN"),
        (7, "7"),
        (True, "true"),
        (dt.date(2024, 1, 31), "2024-01-31"),
        (dt.datetime(2024, 1, 31, 8, 30), "2024-01-31T08:30:00"),  # noqa: DTZ001 - cells have no time zone
        (dt.time(8, 30), "08:30:00"),
        (dt.timedelta(hours=36), "PT36H"),
    ],
)
def test_cell_values_become_bronze_text(value: Any, text: str | None) -> None:
    assert cell_text(value) == text


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("North", "text"),
        ("2024", "year"),
        ("", "empty"),
        (None, "empty"),
        (2024.0, "year"),
        (2024.5, "number"),
        (12.0, "number"),
        (3, "number"),
        (True, "bool"),
        (dt.date(2024, 1, 31), "date"),
        (dt.timedelta(hours=1), "date"),
    ],
)
def test_typed_values_have_layout_kinds(value: Any, kind: str) -> None:
    assert value_kind(value) == kind


def test_cell_references_and_sheet_visibility() -> None:
    assert cell_ref(0, 0) == "A1"
    assert cell_ref(4, 27) == "AB5"
    assert visibility(SheetVisibleEnum.Visible) is None
    assert visibility(SheetVisibleEnum.Hidden) == "hidden"
    assert visibility(SheetVisibleEnum.VeryHidden) == "very_hidden"


# --------------------------------------------------------------------------------------------------- islands
def grid(*rows: str) -> list[int]:
    return [sum(1 << j for j, ch in enumerate(row) if ch == "x") for row in rows]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ((), []),
        (("...", "..."), []),
        (("xx", "xx"), [(0, 1, 0, 1)]),
        (("xx.x", "xx.x"), [(0, 1, 0, 1), (0, 1, 3, 3)]),
        (("xx", "..", "xx"), [(0, 0, 0, 1), (2, 2, 0, 1)]),
        (("xx.x", "xx..", "....", "xxxx"), [(0, 1, 0, 1), (0, 0, 3, 3), (3, 3, 0, 3)]),
        (("xx.x", "...x", "xx.x"), [(0, 0, 0, 1), (0, 2, 3, 3), (2, 2, 0, 1)]),  # cut, then cut again
        ((".....", "..xx.", "..x.."), [(1, 2, 2, 3)]),
    ],
)
def test_islands_are_cut_by_blank_rows_and_columns(
    rows: tuple[str, ...], expected: list[tuple[int, int, int, int]]
) -> None:
    assert islands(grid(*rows)) == expected


def test_header_names_flatten_groups() -> None:
    written_once = [[None, "Q1", None, None, "Q2", None], ["Region", "Jan", "Feb", "Mar", "Apr", "May"]]
    assert header_names(written_once) == [
        "Region",
        "Q1 / Jan",
        "Q1 / Feb",
        "Q1 / Mar",
        "Q2 / Apr",
        "Q2 / May",
    ]
    merged = [["Region", "Sales", "Sales"], ["Region", "2024", "2025"]]
    assert header_names(merged) == ["Region", "Sales / 2024", "Sales / 2025"]
    assert header_names([["a", None], ["b", None]]) == ["a / b", None]
    assert header_names([["  ", "x"]]) == [None, "x"]


# ---------------------------------------------------------------------------------------------------- layout
def test_a_plain_sheet(tmp_path: Path) -> None:
    wb = book(
        ["id", "name", "joined", "active"],
        [1, "Asha", dt.date(2024, 1, 31), True],
        [2, "Ravi", dt.datetime(2024, 2, 1, 9, 15), False],  # noqa: DTZ001 - cells have no time zone
        title="Members",
    )
    [table] = parse(save(wb, tmp_path))
    assert table["name"] == "Members"
    assert table["locator"] == {"sheet": "Members", "range": "A1:D3", "header_rows": 1}
    assert table["columns"] == ["id", "name", "joined", "active"]
    assert values(table) == [
        ["1", "Asha", "2024-01-31", "true"],
        ["2", "Ravi", "2024-02-01T09:15:00", "false"],
    ]
    assert locators(table) == ["sheet=Members!A2:D2", "sheet=Members!A3:D3"]
    assert table["warnings"] == []


def test_titles_and_notes_become_cells_outside_tables(tmp_path: Path) -> None:
    wb = book(
        ["Member list"],
        ["id", "name", "city"],
        [1, "Asha", "Pune"],
        [2, "Ravi", "Goa"],
        [],
        ["Source: registry"],
        title="Members",
    )
    ws = wb.active
    assert ws is not None
    ws.merge_cells("A1:C1")  # a merged title fills the row, yet it is one value
    got = tables(save(wb, tmp_path))
    members = got["Members"]
    assert members["locator"]["range"] == "A2:C4"
    assert members["warnings"] == [f"1 row above the table moved to {LOOSE}"]
    assert values(got[LOOSE]) == [
        ["Members", "A1", "Member list", "preamble"],
        ["Members", "A6", "Source: registry", "outside_table"],
    ]
    assert locators(got[LOOSE]) == ["sheet=Members!A1", "sheet=Members!A6"]


def test_a_table_away_from_a1_keeps_its_place(tmp_path: Path) -> None:
    wb = book()
    ws = wb.active
    assert ws is not None
    ws["C5"], ws["D5"] = "sku", "qty"
    ws["C6"], ws["D6"] = "A-1", 4
    ws["C7"], ws["D7"] = "B-2", 6
    [table] = parse(save(wb, tmp_path))
    assert table["locator"]["range"] == "C5:D7"
    assert locators(table) == ["sheet=Data!C6:D6", "sheet=Data!C7:D7"]


def test_two_header_rows_from_merged_ranges(tmp_path: Path) -> None:
    wb = book()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["B1"], ws["E1"] = "Region", "Q1", "Total"
    ws.merge_cells("A1:A2")
    ws.merge_cells("B1:D1")
    ws.merge_cells("E1:E2")
    ws["B2"], ws["C2"], ws["D2"] = "Jan", "Feb", "Mar"
    for row in (["North", 1, 2, 3, 6], ["South", 4, 5, 6, 15]):
        ws.append(row)
    [table] = parse(save(wb, tmp_path))
    assert table["original_columns"] == ["Region", "Q1 / Jan", "Q1 / Feb", "Q1 / Mar", "Total"]
    assert table["locator"] == {"sheet": "Data", "range": "A1:E4", "header_rows": 2}
    assert values(table)[0] == ["North", "1", "2", "3", "6"]
    assert table["warnings"] == []  # merged ranges in the header only name columns


def test_a_merged_group_above_text_headers(tmp_path: Path) -> None:
    wb = book()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["C1"] = "Contact", "Address"
    ws.merge_cells("A1:B1")
    ws.merge_cells("C1:D1")
    for row in (["name", "phone", "city", "pin"], ["Asha", "98200 11111", "Pune", "411001"]):
        ws.append(row)
    ws.append(["Ravi", "98200 22222", "Goa", "403001"])
    [table] = parse(save(wb, tmp_path))
    assert table["original_columns"] == [
        "Contact / name",
        "Contact / phone",
        "Address / city",
        "Address / pin",
    ]


def test_group_labels_written_once_without_merging(tmp_path: Path) -> None:
    wb = book(
        [None, "Q1", None, None, "Q2", None],
        ["Region", "Jan", "Feb", "Mar", "Apr", "May"],
        ["North", 1, 2, 3, 4, 5],
        ["South", 6, 7, 8, 9, 10],
    )
    [table] = parse(save(wb, tmp_path))
    assert table["locator"]["header_rows"] == 2
    assert table["original_columns"] == ["Region", "Q1 / Jan", "Q1 / Feb", "Q1 / Mar", "Q2 / Apr", "Q2 / May"]


def test_a_blank_header_cell_above_text_is_not_a_second_header(tmp_path: Path) -> None:
    wb = book(["name", None, "city"], ["Asha", "x", "Pune"], ["Ravi", "y", "Goa"], ["Mira", "z", "Agra"])
    [table] = parse(save(wb, tmp_path))
    assert table["locator"]["header_rows"] == 1
    assert values(table)[0] == ["Asha", "x", "Pune"]


def test_a_sheet_of_numbers_has_numbered_columns(tmp_path: Path) -> None:
    wb = book([1, 20.5, 1013], [2, 20.75, 1012], [3, 21, 1011])
    [table] = parse(save(wb, tmp_path))
    assert table["locator"]["header_rows"] == 0
    assert table["original_columns"] == [None, None, None]
    assert table["warnings"] == ["no header row found; columns are numbered"]
    assert values(table)[0] == ["1", "20.5", "1013"]


def test_several_tables_on_one_sheet_in_reading_order(tmp_path: Path) -> None:
    wb = book()
    ws = wb.active
    assert ws is not None
    for col, (head, *rows) in zip("AE", [["right", 1, 2], ["far", 3, 4]], strict=True):
        ws[f"{col}3"] = head
        for i, v in enumerate(rows, start=4):
            ws[f"{col}{i}"] = v
    ws["A8"], ws["B8"] = "code", "label"
    ws["A9"], ws["B9"] = "x1", "one"
    ws["A10"], ws["B10"] = "x2", "two"
    ws["G1"] = "lone note"
    got = parse(save(wb, tmp_path))
    assert [(t["name"], t["locator"].get("range")) for t in got] == [
        ("Data", "A3:A5"),
        ("Data (2)", "E3:E5"),
        ("Data (3)", "A8:B10"),
        (LOOSE, None),
    ]
    assert values(got[-1]) == [["Data", "G1", "lone note", "outside_table"]]


def test_merged_cells_in_the_rows_repeat_their_value(tmp_path: Path) -> None:
    wb = book(["zone", "region"], ["Upper", "North"], [None, "East"], ["Lower", "South"], title="Zones")
    ws = wb.active
    assert ws is not None
    ws.merge_cells("A2:A3")
    [table] = parse(save(wb, tmp_path))
    assert values(table) == [["Upper", "North"], ["Upper", "East"], ["Lower", "South"]]
    assert table["warnings"] == [
        "1 merged cell range in the rows: each cell a range covers repeats its value"
    ]


def test_merged_ranges_without_a_value_change_nothing(tmp_path: Path) -> None:
    wb = book(["a", "b"], [1, 2], [3, 4])
    ws = wb.active
    assert ws is not None
    ws.merge_cells("D1:E2")  # empty: shows nothing, joins nothing
    ws.merge_cells("A9:B9")  # below every value
    ws.merge_cells("B2:B2")  # a single cell
    [table] = parse(save(wb, tmp_path))
    assert table["locator"]["range"] == "A1:B3"
    assert table["warnings"] == []


def test_whitespace_does_not_join_tables_but_stays_inside_one(tmp_path: Path) -> None:
    # .xls keeps whitespace-only text (openpyxl would write it without xml:space and readers drop it)
    path = tmp_path / "spaces.xls"
    path.write_bytes(make_xls([Sheet("Data", [["a", "b", "   ", "c"], [1, " ", None, 3], [2, 3, None, 4]])]))
    got = parse(path, "xls")
    assert [t["locator"]["range"] for t in got] == ["A1:B3", "D1:D3"]
    assert values(got[0])[0] == ["1", " "]


def test_a_tall_block_that_is_no_table_keeps_every_cell(tmp_path: Path) -> None:
    rows = [
        ["note", None] if i % 2 else [None, "note"] for i in range(250)
    ]  # one value per row: never a table
    got = tables(save(book(*rows), tmp_path))
    assert list(got) == [LOOSE]
    assert len(got[LOOSE]["rows"]) == 250


def test_hidden_sheets_are_read_and_flagged(tmp_path: Path) -> None:
    wb = book(["k", "v"], ["a", 1], title="Shown")
    for name, state in (("Hidden", "hidden"), ("Deep", "veryHidden")):
        ws = wb.create_sheet(name)
        ws.sheet_state = state
        ws.append(["k", "v"])
        ws.append(["b", 2])
    got = tables(save(wb, tmp_path))
    assert "visibility" not in got["Shown"]["locator"]
    assert got["Hidden"]["locator"]["visibility"] == "hidden"
    assert got["Hidden"]["warnings"] == ["from a hidden sheet"]
    assert got["Deep"]["warnings"] == ["from a very hidden sheet"]


def test_macros_are_mentioned_never_run(tmp_path: Path) -> None:
    [table] = parse(save(book(["k"], ["a"]), tmp_path), "xlsx", MACROS)
    assert table["warnings"][0] == "the workbook contains macros; they were not run"


def test_empty_sheets_and_chart_sheets_have_no_tables(tmp_path: Path) -> None:
    wb = book(title="Empty")
    wb.create_chartsheet("Chart")
    assert parse(save(wb, tmp_path)) == []


def test_wide_tables_get_smaller_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spreadsheet, "CELLS_PER_BATCH", 4)
    path = save(book(["a", "b"], [1, 2], [3, 4], [5, 6]), tmp_path)
    produced = SpreadsheetParser().parse(
        ParseSource(path, sniffed())
    )  # held: closing it ends the spill files
    table = next(produced)
    assert [batch.num_rows for batch in table.batches] == [2, 1]
    assert list(produced) == []


# -------------------------------------------------------------------------------------------------- formulas
def formula_book(tmp_path: Path) -> Path:
    wb = book(["item", "qty", "price", "total", "share"])
    ws = wb.active
    assert ws is not None
    for i, (item, qty, price) in enumerate([("bolt", 2, 1.5), ("nut", 4, 0.25), ("gift", 0, 0)], start=2):
        ws[f"A{i}"], ws[f"B{i}"], ws[f"C{i}"] = item, qty, price
        ws[f"D{i}"] = f"=B{i}*C{i}"
        ws[f"E{i}"] = f"=D{i}/B{i}"
    return save(wb, tmp_path)


def test_formulas_keep_their_saved_results_and_errors(tmp_path: Path) -> None:
    path = formula_book(tmp_path)
    set_formula_results(path, "Data", {"D2": 3, "D3": 1, "D4": 0, "E2": 1.5, "E3": 0.25, "E4": "#DIV/0!"})
    share_formulas(path, "Data", ["D2", "D3", "D4"])
    got = tables(path)
    assert values(got["Data"]) == [
        ["bolt", "2", "1.5", "3", "1.5"],
        ["nut", "4", "0.25", "1", "0.25"],
        ["gift", "0", "0", "0", "#DIV/0!"],
    ]
    assert values(got["formulas"]) == [
        ["Data", "D2", "B2*C2"],
        ["Data", "E2", "D2/B2"],
        ["Data", "D3", "B3*C3"],  # a shared formula, as Excel shows it in D3
        ["Data", "E3", "D3/B3"],
        ["Data", "D4", "B4*C4"],
        ["Data", "E4", "D4/B4"],
    ]
    assert locators(got["formulas"])[0] == "sheet=Data!D2"
    assert got["formulas"]["warnings"] == []


def test_formulas_without_saved_results(tmp_path: Path) -> None:
    got = tables(formula_book(tmp_path))
    assert values(got["Data"])[0] == ["bolt", "2", "1.5", None, None]
    assert got["formulas"]["warnings"] == [
        "6 formulas without a saved result: those cells are empty in the tables"
        " (the file was written by a program that does not calculate)"
    ]


def test_a_shared_formula_that_cannot_be_expanded(tmp_path: Path) -> None:
    path = save(book(["a"], ['="x'], ["=1"]), tmp_path)  # openpyxl keeps the broken text as written
    set_formula_results(path, "Data", {"A2": "x", "A3": 1})
    share_formulas(path, "Data", ["A2", "A3"])
    got = tables(path)
    assert values(got["formulas"]) == [["Data", "A2", '"x']]
    assert got["formulas"]["warnings"] == ["1 shared formula could not be expanded"]


def test_formula_text_comes_from_ooxml_only(tmp_path: Path) -> None:
    path = formula_book(tmp_path)
    assert "formulas" not in tables(path, "xlsb")  # calamine reads .xlsb/.xls/.ods values without formulas


# ------------------------------------------------------------------------------------------- ooxml reader
def rezip(path: Path, changes: dict[str, bytes | None]) -> Path:
    with zipfile.ZipFile(path) as zf:
        items = {i.filename: zf.read(i) for i in zf.infolist()}
    for name, data in changes.items():
        if data is None:
            items.pop(name, None)
        else:
            items[name] = data
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, data in items.items():
            zf.writestr(name, data)
    path.write_bytes(out.getvalue())
    return path


def collect(path: Path) -> tuple[dict[str, ooxml.SheetExtras], list[tuple[str, str, str]]]:
    seen: list[tuple[str, str, str]] = []
    return ooxml.read_workbook(path, lambda *a: seen.append(a)), seen


def test_ooxml_extras_survive_odd_workbooks(tmp_path: Path) -> None:
    junk = tmp_path / "junk.xlsx"
    junk.write_bytes(b"not a zip")
    assert collect(junk) == ({}, [])
    path = formula_book(tmp_path)
    assert collect(rezip(path, {"xl/workbook.xml": None}))[0] == {}
    path = formula_book(tmp_path)
    assert collect(rezip(path, {"xl/worksheets/sheet1.xml": None}))[0] == {}  # a missing part: no extras
    path = formula_book(tmp_path)
    dtd = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><worksheet/>'
    assert collect(rezip(path, {"xl/worksheets/sheet1.xml": dtd}))[0] == {}  # DTDs are refused, not expanded


def break_deflate(path: Path, member: str) -> Path:
    """Rewrite the workbook deflated, with ``member``'s compressed stream starting with a reserved block type."""
    with zipfile.ZipFile(path) as zf:
        items = {i.filename: zf.read(i) for i in zf.infolist()}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in items.items():
            zf.writestr(name, data)
    data = bytearray(out.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
        info = zf.getinfo(member)
    name_len, extra_len = (
        int.from_bytes(data[info.header_offset + 26 : info.header_offset + 28], "little"),
        int.from_bytes(data[info.header_offset + 28 : info.header_offset + 30], "little"),
    )
    data[info.header_offset + 30 + name_len + extra_len] = 0xFF  # BFINAL=1, BTYPE=11: "invalid block type"
    path.write_bytes(bytes(data))
    return path


def test_ooxml_extras_survive_a_damaged_deflate_stream(tmp_path: Path) -> None:
    # Found by the damaged-file fuzzer (P1-T14): zlib.error escaped the reader and failed the whole parse.
    path = break_deflate(formula_book(tmp_path), "xl/worksheets/sheet1.xml")
    with zipfile.ZipFile(path) as zf, pytest.raises(Exception, match="invalid block type"):
        zf.read("xl/worksheets/sheet1.xml")
    assert collect(path) == ({}, [])


def test_ooxml_reader_details(tmp_path: Path) -> None:
    path = formula_book(tmp_path)
    with zipfile.ZipFile(path) as zf:
        sheet_xml = zf.read("xl/worksheets/sheet1.xml")
        rels = zf.read("xl/_rels/workbook.xml.rels")
    extras, seen = collect(path)  # openpyxl writes absolute targets (/xl/worksheets/sheet1.xml)
    assert extras["Data"].formulas == 6 and len(seen) == 6
    relative = rels.replace(b'Target="/xl/worksheets/', b'Target="worksheets/')
    assert relative != rels
    extras, seen = collect(rezip(formula_book(tmp_path), {"xl/_rels/workbook.xml.rels": relative}))
    assert extras["Data"].formulas == 6 and len(seen) == 6
    # cells without a reference, error cells without a value, and sheets with nothing of interest
    odd = sheet_xml.replace(b'<c r="D2">', b'<c><f>1+1</f></c><c r="X9" t="e"/><c r="D2">', 1)
    extras, _ = collect(rezip(formula_book(tmp_path), {"xl/worksheets/sheet1.xml": odd}))
    assert extras["Data"].errors == {} and extras["Data"].formulas == 6
    plain = save(book(["a"], [1]), tmp_path, "plain.xlsx")
    assert collect(plain) == ({}, [])
    with zipfile.ZipFile(path) as zf:
        assert ooxml.sheet_parts(zf) == {"Data": "xl/worksheets/sheet1.xml"}


def test_ooxml_workbook_parts_that_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = formula_book(tmp_path)
    with zipfile.ZipFile(path) as zf:
        workbook = zf.read("xl/workbook.xml")
    ghost = workbook.replace(b"</sheets>", b'<sheet name="Ghost" sheetId="9"/><sheet sheetId="10"/></sheets>')
    assert ghost != workbook
    with zipfile.ZipFile(rezip(path, {"xl/workbook.xml": ghost})) as zf:
        assert ooxml.sheet_parts(zf) == {
            "Data": "xl/worksheets/sheet1.xml"
        }  # no relationship, no name: skipped
    monkeypatch.setattr(ooxml, "MAX_WORKBOOK_PART", 16)
    with zipfile.ZipFile(path) as zf:
        assert ooxml.sheet_parts(zf) == {}  # an oversized workbook.xml is not read


def test_a_shared_formula_without_its_first_cell(tmp_path: Path) -> None:
    sheet = (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        b'<row r="1"><c r="A1"><f t="shared" si="7"/><v>1</v></c><c r="B1" t="e"><v>#N/A</v></c></row>'
        b"</sheetData></worksheet>"
    )
    seen: list[tuple[str, str, str]] = []
    extras = ooxml.read_sheet(io.BytesIO(sheet), "S", lambda *a: seen.append(a))
    assert (seen, extras.formulas, extras.unexpanded, extras.errors) == ([], 0, 0, {(0, 1): "#N/A"})


# ------------------------------------------------------------------------------------------- other formats
def test_xls_workbooks(tmp_path: Path) -> None:
    data = Sheet(
        "Données",
        [
            ["Région", "Qté", "OK"],
            ["Nord", 12, True],
            ["Sud", XlsError("#DIV/0!"), False],
            [],
            ["Source : export"],
        ],
        merges=[(4, 4, 0, 2)],
    )
    path = tmp_path / "old.xls"
    path.write_bytes(make_xls([data, Sheet("Cachée", [["k"], ["v"]], hidden=True)]))
    got = tables(path, "xls")
    assert values(got["Données"]) == [
        ["Nord", "12", "true"],
        ["Sud", None, "false"],
    ]  # .xls errors read as empty
    assert got["Cachée"]["locator"]["visibility"] == "hidden"
    assert values(got[LOOSE]) == [
        ["Données", "A5", "Source : export", "outside_table"]
    ]  # a merged range once


def test_a_truncated_xls_is_corrupt_even_when_calamine_panics(tmp_path: Path) -> None:
    # Found by the damaged-file fuzzer (P1-T14): calamine's Rust code panics on some cuts ("slice index starts at
    # 1536 but ends at 1484", a failed assertion), and pyo3's PanicException is no Exception.
    data = make_xls([Sheet("Members", [["Members"], ["id", "name"], [1, "Asha"]], merges=[(0, 0, 0, 1)])])
    path = tmp_path / "cut.xls"
    reasons = set()
    for cut in range(0, len(data), 16):
        path.write_bytes(data[:cut])
        try:
            parse(path, "xls")
        except ParseError as exc:
            reasons.add((exc.reason, "stopped on damaged data" in exc.detail))
    assert reasons == {(CORRUPT_FILE, False), (CORRUPT_FILE, True)}


def test_an_xls_whose_sector_chain_loops_is_corrupt_before_calamine_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Found by the damaged-file fuzzer (P1-T14): 24 zeroed bytes make the directory's chain loop; calamine followed it
    # until a 1 GiB allocation failed and the process aborted (signal 6).
    data = bytearray(make_xls([Sheet("Members", [["Members"], ["id", "name"], [1, "Asha"]])]))
    data[508:532] = bytes(24)  # the header's last DIFAT entries and the first FAT entries
    path = tmp_path / "loop.xls"
    path.write_bytes(bytes(data))

    class Unreachable:
        @staticmethod
        def from_path(_: str) -> None:
            raise AssertionError("calamine was given the file")  # it would grow memory without end

    monkeypatch.setattr(spreadsheet, "CalamineWorkbook", Unreachable)
    with pytest.raises(ParseError) as caught:
        parse(path, "xls")
    assert (caught.value.reason, caught.value.detail) == (
        CORRUPT_FILE,
        "a sector chain of the workbook file loops back on itself",
    )


def test_an_xls_sheet_announcing_more_cells_than_xls_allows_is_corrupt_before_calamine_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Found by the damaged-file fuzzer (P1-T14): 34 bytes repeated put a run of cell bytes where a DIMENSIONS record's
    # rows were read; calamine reserved some 235 TB for the sheet and the process aborted (signal 6).
    rows: list[list[object]] = [
        ["Members"],
        ["id", "name", "joined"],
        [1, "Asha", 45383.0],
        [2, "Ravi", "2024-04-02"],
    ]
    original = make_xls([Sheet("Members", rows, merges=[(0, 0, 0, 2)])])
    path = tmp_path / "members.xls"
    path.write_bytes(original[:2128] + original[2094:2128] + original[2128:])

    class Unreachable:
        @staticmethod
        def from_path(_: str) -> None:
            raise AssertionError("calamine was given the file")  # it would abort the process

    monkeypatch.setattr(spreadsheet, "CalamineWorkbook", Unreachable)
    with pytest.raises(ParseError) as caught:
        parse(path, "xls")
    assert (caught.value.reason, caught.value.detail) == (CORRUPT_FILE, biff.ANNOUNCED_TOO_MANY)


def test_ods_workbooks(tmp_path: Path) -> None:
    sheet = Sheet(
        "Stock",
        [["item", "qty", "since", "shift"], ["bolt", 3, dt.date(2024, 1, 31), dt.timedelta(hours=36)]],
    )
    path = tmp_path / "stock.ods"
    path.write_bytes(make_ods([sheet]))
    [table] = parse(path, "ods")
    assert values(table) == [
        ["bolt", "3", "2024-01-31", "PT36H00M00S"]
    ]  # calamine gives ODS durations as text


# ---------------------------------------------------------------------------------------------------- errors
def test_unreadable_workbooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    junk = tmp_path / "junk.xlsx"
    junk.write_bytes(b"PK" + bytes(64))
    with pytest.raises(ParseError) as exc:
        parse(junk)
    assert exc.value.reason == CORRUPT_FILE and "junk" not in exc.value.detail

    class Locked:
        @staticmethod
        def from_path(_: str) -> None:
            raise PasswordError("locked")

    monkeypatch.setattr(spreadsheet, "CalamineWorkbook", Locked)
    with pytest.raises(ParseError) as exc:
        parse(junk)
    assert exc.value.reason == ENCRYPTED_FILE


def test_an_unreadable_worksheet() -> None:
    class Broken:
        def get_sheet_by_name(self, _: str) -> None:
            raise CalamineError("bad sheet")

    with pytest.raises(ParseError) as exc:
        spreadsheet._worksheet(Broken(), "Data")  # type: ignore[arg-type]
    assert exc.value.reason == CORRUPT_FILE and exc.value.detail == "unreadable worksheet (CalamineError)"


def test_sheets_past_the_cell_budget_are_refused(tmp_path: Path) -> None:
    path = save(book(["a", "b"], [1, 2], [3, 4]), tmp_path)
    with pytest.raises(ParseError) as exc:
        parse(path, parser=SpreadsheetParser(max_cells=5))
    assert exc.value.reason == SHEET_TOO_LARGE


def test_detection_and_routing() -> None:
    parser = SpreadsheetParser()
    assert [parser.detect(sniffed(f)) for f in ("xlsx", "xlsb", "xls", "ods", "text")] == [0.9] * 4 + [0.0]
    chosen = default_registry().choose(sniffed("xls"))
    assert chosen is not None and chosen.name == "spreadsheet"


def test_bronze_from_a_workbook(tmp_path: Path) -> None:
    path = formula_book(tmp_path)
    out = tmp_path / "bronze"
    out.mkdir()
    datasets = parse_to_bronze(SpreadsheetParser(), ParseSource(path, sniffed()), out)
    assert [d.name for d in datasets] == ["Data", "formulas"]
    meta = pq.read_schema(out / datasets[0].dataset / "part-00000.parquet").metadata
    assert json.loads(meta[b"dcs.source_locator"]) == {"sheet": "Data", "range": "A1:E4", "header_rows": 1}


# --------------------------------------------------------------------------------------------- golden corpus
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.iterdir() if p.suffix != ".json"), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff: it is the parser's behaviour)."""
    sniffed_file = sniff(BytesSource(path.read_bytes()), extension_of(path.name))
    parser = default_registry().choose(sniffed_file)
    assert parser is not None and parser.name == "spreadsheet"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed_file)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
