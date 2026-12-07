"""Delimited parser (P1-T4a): encoding, dialect, layout, ragged rows, the golden corpus and a round-trip property."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNKNOWN_ENCODING, SniffResult
from parse_worker.formats import ParseError, ParseSource, default_registry, delimited, parse_to_bronze
from parse_worker.formats.delimited import (
    DELIMITERS,
    DelimitedParser,
    Dialect,
    cell_kind,
    detect_encoding,
    looks_like_header,
    oddness,
    sniff_dialect,
)
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "delimited"
NL = chr(10)
PREAMBLE_AND_RAGGED = [
    "Sales report",
    "Generated 2026-01-01",
    "",
    "Name,Amount",
    "Asha,10",
    "Ravi,20,extra",
    "Kiran",
    "Meena,5,,",
    ",,",
]


def text_file(ext: str | None = ".csv", encoding: str | None = None) -> SniffResult:
    return SniffResult("text", "text/plain", ext, encoding, [])


def parse(
    directory: Path,
    data: bytes,
    ext: str | None = ".csv",
    encoding: str | None = None,
    parser: DelimitedParser | None = None,
) -> list[dict[str, Any]]:
    path = directory / "input"
    path.write_bytes(data)
    return snapshot((parser or DelimitedParser()).parse(ParseSource(path, text_file(ext, encoding))))


def values(table: dict[str, Any]) -> list[list[str | None]]:
    return [[row[c] for c in table["columns"]] for row in table["rows"]]


def lines(table: dict[str, Any]) -> list[str]:
    return [row["__dcs_source_locator"] for row in table["rows"]]


# --------------------------------------------------------------------------------------------------- encoding
EURO = "Name;Ville;Montant\n" + "".join(f"André Müller {i};Créteil;{i},50 €\n" for i in range(40))
JAPANESE = "名前,都市,金額\n" + "".join(f"山田太郎{i},東京,{i}\n" for i in range(30))


@pytest.mark.parametrize(
    ("codec", "text"),
    [
        ("cp1252", EURO),
        ("cp1252", "Name;Stadt\nMüller;Köln\n"),
        ("cp1252", "id,name,city\n1,José García,Málaga\n2,François,Besançon\n3,Søren,Århus\n"),
        ("cp1250", "Miasto,Ulica\nŁódź,Piękna\nKraków,Żółta\nGdańsk,Morska\n"),
        ("cp1251", "Имя,Город\nИван,Москва\n"),
        ("cp932", JAPANESE),
        ("gb18030", "姓名,城市\n张伟,北京\n李娜,上海\n王芳,广州\n"),
        ("big5", "姓名,城市\n陳大文,台北\n林小美,高雄\n"),
        ("cp949", "이름,도시\n김민수,서울\n이지은,부산\n"),
        ("cp1253", "Όνομα,Πόλη\nΓιώργος,Αθήνα\n"),
    ],
    ids=[
        "cp1252-long",
        "cp1252-short",
        "cp1252-names",
        "cp1250",
        "cp1251",
        "cp932",
        "gb18030",
        "big5",
        "cp949",
        "cp1253",
    ],
)
def test_legacy_encodings_decode_to_the_original_text(codec: str, text: str) -> None:
    data = text.encode(codec)
    assert data.decode(detect_encoding(data)) == text


def test_utf8_and_hints() -> None:
    assert detect_encoding("Café,₹".encode()) == "utf-8"
    assert detect_encoding(b"plain ascii") == "utf-8"
    assert detect_encoding(b"\xff\xfea\x00", "utf-16-le") == "utf-16-le"  # the sniff's byte-order mark wins
    assert detect_encoding(b"x", "UTF8") == "utf-8"
    cut = "é".encode() * 10 + "é".encode()[:1]  # a sample that ends inside a character
    assert detect_encoding(cut, complete=False) == "utf-8"
    assert detect_encoding(cut, complete=True) != "utf-8"


def test_bytes_that_are_no_text_are_refused() -> None:
    with pytest.raises(ParseError) as err:
        detect_encoding(bytes(range(256)) * 4)
    assert err.value.reason == UNKNOWN_ENCODING


def test_a_cut_legacy_sample_is_judged_on_whole_lines() -> None:
    data = EURO.encode("cp1252")
    cut = data[: len(data) - 3]  # the sample ends mid-line
    assert cut.decode(detect_encoding(cut, complete=False), "replace").startswith(EURO[:200])


def test_the_counting_error_handler_only_decodes() -> None:
    with pytest.raises(UnicodeEncodeError):
        chr(0xD800).encode("utf-8", errors="dcs-delimited-replace")  # a lone surrogate cannot be encoded


def test_oddness_flags_misread_text() -> None:
    assert oddness("Łódź, Kraków, Żółta") == 0  # Polish read as Windows-1250
    assert oddness("£ódŸ, ¯ó³ta") >= 3  # the same bytes read as Windows-1252
    assert oddness("12 € and 50 °") == 0  # symbols next to numbers are normal
    assert oddness("a\x85b") == 2  # a C1 control character


# ---------------------------------------------------------------------------------------------------- dialect
@pytest.mark.parametrize(
    ("text", "ext", "expected"),
    [
        ("a,b,c\n1,2,3\n4,5,6\n", ".csv", Dialect(",", '"')),
        ("Name;Amount\nAsha;1,50\nRavi;2,75\n", ".csv", Dialect(";", '"')),  # decimal commas
        ("a\tb\n1\t2\n", ".txt", Dialect("\t", '"')),
        ("a|b\n1|2\n", None, Dialect("|", '"')),
        ("a;b|c\n1;2|3\n", ".psv", Dialect("|", '"')),  # equally consistent: the extension decides
        ("a;b,c\n1;2,3\n", ".csv", Dialect(",", '"')),
        ("a,b\n'x,y',1\n'z,w',2\n", ".csv", Dialect(",", "'")),
        (NL.join(PREAMBLE_AND_RAGGED), ".csv", Dialect(",", '"')),
        ("", ".tsv", Dialect("\t", '"')),  # nothing to go on
        # Read with ', the quoted line break makes two records, one of them full width: the share of lines that
        # are in full records is what counts (P1-T14; the corpus's ragged_quotes.csv).
        (
            'id,name,comment\n1,"Asha","fine"\n2,"Ravi,"unbalanced\n3,Kiran,"multi\nline"\n4,x,"\n',
            None,
            Dialect(",", '"'),
        ),
    ],
)
def test_dialect_sniffing(text: str, ext: str | None, expected: Dialect) -> None:
    assert sniff_dialect(text, ext) == expected


def test_a_single_column_with_occasional_commas_stays_one_column(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, NL.join(["Comment", "Good", "Bad, very bad", "Fine", "OK"]).encode())
    assert table["columns"] == ["Comment"]
    assert values(table) == [["Good"], ["Bad, very bad"], ["Fine"], ["OK"]]


# ----------------------------------------------------------------------------------------------------- layout
@pytest.mark.parametrize(
    ("cell", "kind"),
    [
        ("", "empty"),
        ("  ", "empty"),
        ("yes", "bool"),
        ("2024", "year"),
        ("1,234.50", "number"),
        ("-12", "number"),
        ("(1,234)", "number"),
        ("₹1,200", "number"),
        ("12%", "number"),
        ("1e5", "number"),
        ("+91 98200 12345", "number"),
        ("2026-01-31", "date"),
        ("31/01/2026", "date"),
        ("31-Jan-2026", "date"),
        ("Jan 31, 2026", "date"),
        ("31 Jan 2026", "date"),
        ("2026-01-31T10:00:00Z", "date"),
        ("10:30 am", "date"),
        ("asha@example.com", "email"),
        ("INV-001", "code"),
        ("Asha Rao", "text"),
    ],
)
def test_cell_kinds(cell: str, kind: str) -> None:
    assert cell_kind(cell) == kind


ALL_TEXT_WITHOUT_HEADER = "Asha,Rao\nRavi,Kumar\nMeena,Iyer\n"
HEADER_CASES: list[tuple[str, bool]] = [
    ("name,email,city\nAsha Rao,asha@example.com,Pune\nRavi K,ravi@example.com,Delhi\n", True),
    ("id,amount,date\n1,10.50,2026-01-02\n2,7.00,2026-01-03\n", True),
    ("Invoice No,Customer,Total\nINV-001,Acme Ltd,1200\nINV-002,Globex,850\n", True),
    ("Date;Description;Debit;Credit\n02/01/2026;Rent;15000;\n03/01/2026;Salary;;80000\n", True),
    ("SKU\tQty\tPrice\nA-100\t5\t99.90\nB-220\t12\t15.00\n", True),
    ("Employee|Department|Joined\nMeena|Finance|2019-04-01\nKiran|Sales|2021-11-15\n", True),
    ("first_name,last_name\nAsha,Rao\nRavi,Kumar\n", True),
    ("Active,Name\nyes,Asha\nno,Ravi\n", True),
    ("Phone,Name\n+91 98200 12345,Asha\n+91 99300 54321,Ravi\n", True),
    ("Year,Revenue\n2024,1200000\n2025,1500000\n", True),
    ("GSTIN,Party\n27AAPFU0939F1ZV,Acme\n29ABCDE1234F1Z5,Globex\n", True),
    ("Month,Sales\nJan 2026,100\nFeb 2026,120\n", True),
    ("Amount (INR),Notes\n1500,paid\n2300,pending\n", True),
    ("Email\nasha@example.com\nravi@example.com\n", True),
    ("Code,Description,Rate %\nHSN1001,Rice,5\nHSN1002,Wheat,5\n", True),
    ("Customer List\nExported 2026-01-01\n\nName,City\nAsha,Pune\nRavi,Delhi\n", True),
    ("Q1,Q2,Q3,Q4\n100,200,300,400\n110,210,310,410\n", True),
    ("Region,2024,2025\nNorth,1200.50,1300.75\nSouth,900.00,950.25\n", True),
    ("Timestamp,Reading\n2026-01-01T10:00:00Z,12.5\n2026-01-01T11:00:00Z,12.7\n", True),
    ("Name,Age\nAsha,34\nRavi,29\n", True),
    ("Branch;Manager;Opened;Staff\nPune;Asha;2019;12\nDelhi;Ravi;2021;8\n", True),
    ("txn_id,posted_on,amount,currency\nT1,2026-01-02,100.00,INR\nT2,2026-01-03,250.50,INR\n", True),
    ("Part No.,Description,Unit,Stock\nP-01,Bolt M8,pcs,1200\nP-02,Nut M8,pcs,900\n", True),
    ("1,10.50,2026-01-02\n2,7.00,2026-01-03\n3,9.25,2026-01-04\n", False),
    ("INV-001,Acme Ltd,1200\nINV-002,Globex,850\nINV-003,Initech,300\n", False),
    ("asha@example.com,Pune\nravi@example.com,Delhi\n", False),
    ("2026-01-01,Rent,15000\n2026-01-02,Food,300\n", False),
    ("12.5|13.0|11.8\n12.7|13.2|11.9\n", False),
    ("yes,Asha\nno,Ravi\nyes,Meena\n", False),
    ("A-100\t5\t99.90\nB-220\t12\t15.00\n", False),
    ("100\n200\n300\n", False),
    ("+91 98200 12345,Asha\n+91 99300 54321,Ravi\n", False),
    ("2024,1200000\n2025,1500000\n", False),
    ("M-001,Asha,34\nM-002,Ravi,29\nM-003,Meena,41\n", False),
    ("02/01/2026;Rent;15000;\n03/01/2026;Salary;;80000\n", False),
    ("2026-01-01 00:00|12.5|230.1\n2026-01-01 01:00|12.7|229.8\n", False),
    ("1,1,2026-01-01\n", False),
    ("a,b,c\n", True),  # a header and no rows
    (ALL_TEXT_WITHOUT_HEADER, False),  # known miss: text above text has no evidence; read with a header
]


def test_an_empty_record_is_never_a_header() -> None:
    assert not looks_like_header(["", " "], [["1", "2"]])


def test_header_detection_accuracy_is_at_least_95_percent(tmp_path: Path) -> None:
    misses = []
    for text, expected in HEADER_CASES:
        (table, *_) = parse(tmp_path, text.encode())
        if ("header_line" in table["locator"]) != expected:
            misses.append(text)
    assert len(misses) <= 0.05 * len(HEADER_CASES), misses
    assert misses == [ALL_TEXT_WITHOUT_HEADER]  # the documented limitation, nothing else


# ------------------------------------------------------------------------------------------------------ parse
def test_a_plain_csv(tmp_path: Path) -> None:
    data = NL.join(["name,amount,date", "Asha,10.5,2026-01-02", "Ravi,7,2026-01-03"]).encode()
    (table,) = parse(tmp_path, data)
    assert table["name"] == "data"
    assert table["locator"] == {"encoding": "utf-8", "delimiter": ",", "quote": '"', "header_line": 1}
    assert table["columns"] == ["name", "amount", "date"]
    assert values(table) == [["Asha", "10.5", "2026-01-02"], ["Ravi", "7", "2026-01-03"]]
    assert lines(table) == ["line=2", "line=3"]
    assert table["warnings"] == []


def test_quoted_fields_keep_delimiters_quotes_and_line_breaks(tmp_path: Path) -> None:
    data = b'id,note\r\n1,"multi\r\nline, with ""quotes"""\r\n2,plain\r\n'
    (table,) = parse(tmp_path, data)
    assert values(table) == [["1", 'multi\r\nline, with "quotes"'], ["2", "plain"]]
    assert lines(table) == ["line=2", "line=4"]  # a row points at the line its record starts on


def test_old_mac_line_ends(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, b"a,b\r1,2\r3,4\r")
    assert values(table) == [["1", "2"], ["3", "4"]]
    assert lines(table) == ["line=2", "line=3"]


def test_values_stay_as_received(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, b" Member  Name ,City,\n  Asha ,,x\n")
    assert table["original_columns"] == [" Member  Name ", "City", None]
    assert table["columns"] == ["Member Name", "City", "column_3"]
    assert values(table) == [["  Asha ", "", "x"]]


def test_preamble_and_ragged_rows_go_to_the_quarantine_table(tmp_path: Path) -> None:
    data = NL.join(PREAMBLE_AND_RAGGED).encode()
    table, quarantined = parse(tmp_path, data)
    assert table["locator"]["header_line"] == 4
    assert values(table) == [["Asha", "10"], ["Kiran", None], ["Meena", "5"]]
    assert lines(table) == ["line=5", "line=7", "line=8"]
    assert table["warnings"] == [
        "2 rows before the table moved to the quarantine table",
        "2 blank or empty rows skipped",
        "1 short row padded with empty cells",
        "1 row with more fields than columns moved to the quarantine table",
    ]
    assert quarantined["name"] == "quarantined rows"
    assert quarantined["locator"] == {
        "encoding": "utf-8",
        "delimiter": ",",
        "quote": '"',
        "quarantine_of": "data",
    }
    assert values(quarantined) == [
        ["preamble", "1", '["Sales report"]'],
        ["preamble", "1", '["Generated 2026-01-01"]'],
        ["too_many_fields", "3", '["Ravi", "20", "extra"]'],
    ]
    assert lines(quarantined) == ["line=1", "line=2", "line=6"]


PAGED = [
    "Page,1",
    "Date,Description,Amount",
    "2025-12-01,tea,10.00",
    "2025-12-02,milk,4.50",
    "Page,2",
    "Date,Description,Amount",
    "2025-12-03,bread,3.00",
    "Page,3",
]


def test_a_paged_reports_page_lines_and_repeated_headers_go_to_the_quarantine_table(tmp_path: Path) -> None:
    # P1-T14 (corpus file repeated_header_rows.csv): "Page,1" fills two of three cells and was taken for the header.
    table, quarantined = parse(tmp_path, NL.join(PAGED).encode())
    assert table["original_columns"] == ["Date", "Description", "Amount"]
    assert values(table) == [
        ["2025-12-01", "tea", "10.00"],
        ["2025-12-02", "milk", "4.50"],
        ["2025-12-03", "bread", "3.00"],
    ]
    assert table["warnings"] == [
        "1 row before the table moved to the quarantine table",
        "1 repeated header row moved to the quarantine table",
        "2 rows repeating the lines before the table moved to the quarantine table",
    ]
    assert values(quarantined) == [
        ["preamble", "2", '["Page", "1"]'],
        ["preamble", "2", '["Page", "2"]'],
        ["repeated_header", "3", '["Date", "Description", "Amount"]'],
        ["preamble", "2", '["Page", "3"]'],
    ]
    assert lines(quarantined) == ["line=1", "line=5", "line=6", "line=8"]


@pytest.mark.parametrize(
    ("rows", "header"),
    [
        (["id,name", "1,Asha,x", "2,Ravi,y", "3,Meena,z"], ["id", "name", None]),
        (["name,city", "Asha,Pune,blue", "Ravi,Delhi,green", "Meena,Goa,red"], ["name", "city", None]),
    ],
)
def test_a_short_header_stays_unless_a_clear_header_follows(
    tmp_path: Path, rows: list[str], header: list[str]
) -> None:
    """The record under each short header is not clearly a header itself (numbers above numbers, text above text)."""
    (table,) = parse(tmp_path, NL.join(rows).encode())
    assert table["original_columns"] == header and len(table["rows"]) == 3


def test_a_row_like_the_header_is_kept_when_it_differs(tmp_path: Path) -> None:
    (table,) = parse(
        tmp_path, NL.join(["Date,Description,Amount", "2025-12-01,tea,1", "Date,Desc,Amount"]).encode()
    )
    assert values(table)[-1] == ["Date", "Desc", "Amount"]  # not the header: only exact repeats are moved


def test_rows_past_the_first_records_stream_through_the_same_rules(tmp_path: Path) -> None:
    body = [f"{i},item {i}" for i in range(1, 501)]
    body[299] = ",,"  # an empty record and a blank line, also long after
    body[349] = ""
    body[399] = "400,item 400,surprise"
    (table, quarantined) = parse(tmp_path, NL.join(["id,item", *body]).encode())
    assert len(table["rows"]) == 497
    assert lines(table)[-1] == "line=501"
    assert table["warnings"] == [
        "2 blank or empty rows skipped",
        "1 row with more fields than columns moved to the quarantine table",
    ]
    assert values(quarantined) == [["too_many_fields", "3", '["400", "item 400", "surprise"]']]
    assert lines(quarantined) == ["line=401"]


def test_without_a_header_columns_are_numbered(tmp_path: Path) -> None:
    (table,) = parse(tmp_path, b"1,2,3\n4,5,6\n", ".txt")
    assert table["locator"]["first_line"] == 1
    assert table["columns"] == ["column_1", "column_2", "column_3"]
    assert table["original_columns"] == [None, None, None]
    assert values(table) == [["1", "2", "3"], ["4", "5", "6"]]
    assert table["warnings"] == ["no header row found; columns are numbered"]


def test_byte_order_marks_never_reach_the_header(tmp_path: Path) -> None:
    utf16 = ("\ufeff" + "नाम\tCity\nअनिता\tPune\n").encode("utf-16-le")
    (table,) = parse(tmp_path, utf16, ".tsv", "utf-16-le")
    assert table["columns"] == ["नाम", "City"]
    (table,) = parse(tmp_path, "\ufeffa,b\n1,2\n".encode(), ".csv", None)  # no hint: read as UTF-8
    assert table["columns"] == ["a", "b"]


def test_a_file_of_blank_lines_has_no_table(tmp_path: Path) -> None:
    assert parse(tmp_path, b"\n\n   \n,,\n") == []


def test_an_unbalanced_quote_is_a_corrupt_file(tmp_path: Path) -> None:
    data = b'a,b\n1,"' + b"SECRETVALUE" * 500 + b"\n2,3\n"
    with pytest.raises(ParseError) as err:
        parse(tmp_path, data, parser=DelimitedParser(field_limit=1000))
    assert err.value.reason == CORRUPT_FILE
    assert "unbalanced quote" in err.value.detail
    assert "SECRET" not in err.value.detail  # never a value from the file


def test_other_reader_errors_are_a_corrupt_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        line_num = 0

        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def __iter__(self) -> Iterator[list[str]]:
            raise csv.Error("boom")

    monkeypatch.setattr(delimited.csv, "reader", Broken)
    with pytest.raises(ParseError) as err:
        parse(tmp_path, b"a,b\n1,2\n")
    assert (err.value.reason, err.value.detail) == (CORRUPT_FILE, "unreadable delimited text near line 1")


def test_too_many_columns(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as err:
        parse(tmp_path, b"a,b,c,d\n1,2,3,4\n", parser=DelimitedParser(max_columns=3))
    assert err.value.reason == TOO_MANY_COLUMNS


def test_undecodable_bytes_after_the_sample_are_replaced_and_counted(tmp_path: Path) -> None:
    data = ("name,city\n" + "Asha,Pune\n" * 20).encode() + b"Ren\xe9,Lyon\n"
    (table,) = parse(tmp_path, data, parser=DelimitedParser(sample_bytes=64))
    assert table["locator"]["encoding"] == "utf-8"
    assert values(table)[-1] == ["Ren\ufffd", "Lyon"]
    assert table["warnings"] == ["1 undecodable byte replaced with U+FFFD (not valid utf-8)"]


def test_the_table_must_be_consumed_before_the_quarantine(tmp_path: Path) -> None:
    path = tmp_path / "input"
    path.write_bytes(b"a,b\n1,2,3\n")
    tables = DelimitedParser().parse(ParseSource(path, text_file()))
    next(tables)
    with pytest.raises(RuntimeError, match="consumed"):
        next(tables)


def test_wide_tables_use_smaller_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delimited, "CELLS_PER_BATCH", 4)
    path = tmp_path / "input"
    path.write_bytes(NL.join(["a,b", *(f"x{i},{i}" for i in range(5))]).encode())
    table = next(DelimitedParser().parse(ParseSource(path, text_file())))
    assert [b.num_rows for b in table.batches] == [2, 2, 1]


# --------------------------------------------------------------------------------------------- routing, Bronze
@pytest.mark.parametrize(
    ("fmt", "ext", "score"),
    [
        ("text", ".csv", 0.9),
        ("text", ".tsv", 0.9),
        ("text", ".psv", 0.9),
        ("text", ".txt", 0.6),
        ("text", ".dat", 0.4),
        ("text", None, 0.5),
        ("text", ".xls", 0.3),
        ("text", ".xlsx", 0.3),
        ("text", ".ods", 0.3),
        ("text", ".md", 0.0),
        ("json", ".csv", 0.0),
        ("log", ".log", 0.0),
    ],
)
def test_detect_scores_text_files_by_extension(fmt: str, ext: str | None, score: float) -> None:
    assert DelimitedParser().detect(SniffResult(fmt, "text/plain", ext)) == score


def test_text_named_as_a_spreadsheet_is_read_with_a_warning(tmp_path: Path) -> None:
    # A portal's "Excel" download that is really CSV: the bytes say text, so it is read, and the name is flagged.
    (table,) = parse(tmp_path, b"Name,Amount\r\nAsha,1.00\r\n", ".xls")
    assert values(table) == [["Asha", "1.00"]]
    assert table["warnings"] == ["the file is named .xls but holds delimited text; read as text"]
    (csv_table,) = parse(tmp_path, b"Name,Amount\r\nAsha,1.00\r\n", ".csv")
    assert csv_table["warnings"] == []


def test_the_default_registry_routes_delimited_text() -> None:
    chosen = default_registry().choose(text_file(".csv"))
    assert chosen is not None and chosen.name == "delimited"
    # The bytes decide, not the name: JSON called .csv goes to the structured parser, never to delimited.
    json_named_csv = default_registry().choose(SniffResult("json", "application/json", ".csv"))
    assert json_named_csv is not None and json_named_csv.name == "structured"
    html_named_csv = default_registry().choose(SniffResult("html", "text/html", ".csv"))
    assert html_named_csv is not None and html_named_csv.name == "documents"  # read in parse-docs (ADR-0028)


def test_counts_reach_the_bronze_datasets(tmp_path: Path) -> None:
    path = tmp_path / "input"
    path.write_bytes(NL.join(["Report", "id,item", "1,a", "2", "3,c,extra"]).encode())
    out = tmp_path / "out"
    out.mkdir()
    table, quarantined = parse_to_bronze(DelimitedParser(), ParseSource(path, text_file()), out)
    assert (table.dataset, quarantined.dataset) == ("t001_data", "t002_quarantined_rows")
    assert (table.row_count, quarantined.row_count) == (2, 2)
    assert table.parser == quarantined.parser == "delimited/1"
    assert table.warnings == [
        "1 row before the table moved to the quarantine table",
        "1 short row padded with empty cells",
        "1 row with more fields than columns moved to the quarantine table",
    ]
    meta = pq.read_schema(out / "t002_quarantined_rows" / "part-00000.parquet").metadata
    assert meta[b"dcs.table"] == b"quarantined rows"


# --------------------------------------------------------------------------------------------- golden corpus
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.iterdir() if p.suffix != ".json"), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff: it is the parser's behaviour)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "delimited"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------------------- property
_NAMES = st.from_regex(r"[A-Za-z]([A-Za-z ]{0,8}[A-Za-z])?", fullmatch=True).filter(
    lambda s: s.lower() not in {"y", "n", "yes", "no", "true", "false"}
)


@st.composite
def written_tables(draw: st.DrawFn) -> tuple[bytes, str | None, list[str], list[list[str]]]:
    """A table written by Python's csv writer in any dialect and encoding: column 1 holds integers, the others any
    text (quotes, line breaks, the delimiter itself, non-ASCII). Other candidate delimiters stay out of the values:
    with them a file is ambiguous for any reader."""
    delimiter = draw(st.sampled_from(DELIMITERS))
    width = draw(st.integers(1, 5))
    headers = draw(st.lists(_NAMES, min_size=width, max_size=width, unique_by=str.casefold))
    alphabet = st.sampled_from([*"abXY09 '\"", NL, chr(13), "é", "₹", "中", delimiter])
    text = st.text(alphabet, max_size=10)
    row = st.tuples(st.integers(0, 10**6).map(str), st.lists(text, min_size=width - 1, max_size=width - 1))
    rows = draw(st.lists(row.map(lambda r: [r[0], *r[1]]), min_size=1, max_size=12))
    quoting = draw(st.sampled_from([csv.QUOTE_MINIMAL, csv.QUOTE_ALL]))
    terminator = draw(st.sampled_from(["\r\n", NL]))
    buffer = io.StringIO()
    csv.writer(buffer, delimiter=delimiter, quoting=quoting, lineterminator=terminator).writerows(
        [headers, *rows]
    )
    content = buffer.getvalue()
    encoding = draw(st.sampled_from(["utf-8", "utf-8-sig", "utf-16-le"]))
    if encoding == "utf-16-le":
        return ("\ufeff" + content).encode("utf-16-le"), "utf-16-le", headers, rows
    return content.encode(encoding), (None if encoding == "utf-8" else encoding), headers, rows


@settings(max_examples=200, deadline=None)
@given(written_tables())
def test_any_table_a_csv_writer_produces_reads_back(
    case: tuple[bytes, str | None, list[str], list[list[str]]],
) -> None:
    data, hint, headers, rows = case
    with tempfile.TemporaryDirectory() as tmp:
        tables = parse(Path(tmp), data, ".csv", hint)
    assert len(tables) == 1
    (table,) = tables
    assert table["original_columns"] == headers
    assert values(table) == rows
    numbers = [int(loc.removeprefix("line=")) for loc in lines(table)]
    assert numbers == sorted(set(numbers))
