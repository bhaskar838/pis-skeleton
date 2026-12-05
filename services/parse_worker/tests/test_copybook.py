"""Fixed-width and mainframe files read with their COBOL copybook (P1-T7d, ADR-0033): the compiler, the values
(zoned, packed, binary, floating point), the framing (fixed, RDW, lines) and what is never dropped."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats import copybook as cb
from parse_worker.formats.base import SOURCE_LOCATOR as LOC
from parse_worker.formats.copybook import (
    CopybookError,
    CopybookParser,
    InvalidValueError,
    columns_of,
    compile_copybook,
    ibm_float,
    plain_decimal,
)
from parse_worker.pipeline import route_decision
from parse_worker.sniff import MIME, BytesSource, sniff
from parse_worker.testing import snapshot

CUSTOMER = """      * Customer master, as the mainframe team sent it
000100 01  CUSTOMER-RECORD.
000200     05  CUST-ID           PIC 9(6).
000300     05  CUST-NAME         PIC X(20).
000400     05  BALANCE           PIC S9(7)V99 COMP-3.
000500     05  LIMIT-AMT         PIC S9(5)V99.
000600     05  ORDERS            PIC 9(4) COMP.
000700     05  PHONE OCCURS 2 TIMES PIC X(10).
000800     05  FILLER            PIC X(3).
000900     05  STATUS-CODE       PIC X.
001000         88  ACTIVE        VALUE 'A'.
"""

ORDERS = """01 ORDER-REC.
   05 ORDER-ID PIC 9(4).
   05 HOME-ADDRESS.
      10 CITY PIC X(6).
   05 WORK-ADDRESS.
      10 CITY PIC X(6).
   05 DATE-TEXT PIC X(8).
   05 DATE-PARTS REDEFINES DATE-TEXT.
      10 YYYY PIC 9(4).
      10 MM PIC 99.
      10 DD PIC 99.
   05 LINE-COUNT PIC 9.
   05 ORDER-LINE OCCURS 1 TO 3 TIMES DEPENDING ON LINE-COUNT.
      10 SKU PIC X(3).
      10 QTY PIC S9(3) SIGN LEADING SEPARATE.
"""

BINARY = SniffResult("binary", MIME["binary"], "dat", None)
TEXT = SniffResult("text", MIME["text"], "txt", None)


def ebcdic(text: str) -> bytes:
    return text.encode("cp037")


def customer(
    cid: str, name: str, balance: bytes, limit: str, orders: int, phones: tuple[str, str], status: str
) -> bytes:
    record = (
        ebcdic(cid)
        + ebcdic(name.ljust(20))
        + balance
        + ebcdic(limit)
        + orders.to_bytes(2, "big")
        + ebcdic(phones[0].ljust(10) + phones[1].ljust(10) + "   " + status)
    )
    assert len(record) == 64
    return record


ASHA = customer("000123", "ASHA RAO", bytes.fromhex("001234567D"), "005000{", 42, ("9845000000", ""), "A")
RAVI = customer("000124", "RAVI KUMAR", bytes.fromhex("000000100C"), "001234J", 7, ("8012345678", "1"), "I")
BAD = customer("00012X", "BAD", bytes.fromhex("12345678FF"), "       ", 0, ("", ""), " ")


def rdw(*records: bytes) -> bytes:
    return b"".join((len(r) + 4).to_bytes(2, "big") + b"\0\0" + r for r in records)


def parse(
    tmp_path: Path, data: bytes, copybook: str | bytes = CUSTOMER, sniffed: SniffResult = BINARY
) -> list[dict[str, Any]]:
    path, memo = tmp_path / "data.dat", tmp_path / "data.cpy"
    path.write_bytes(data)
    memo.write_bytes(copybook.encode() if isinstance(copybook, str) else copybook)
    return snapshot(CopybookParser().parse(ParseSource(path, sniffed, memo)))


def rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if v is not None} for r in table["rows"]]


def fails(
    tmp_path: Path, data: bytes, copybook: str | bytes = CUSTOMER, sniffed: SniffResult = BINARY
) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(tmp_path, data, copybook, sniffed)
    return caught.value


def layout_error(text: str) -> str:
    with pytest.raises(CopybookError) as caught:
        compile_copybook(text)
    return str(caught.value)


# ============================================================================================== compiler
def test_a_fixed_format_copybook_compiles_to_its_record_layout() -> None:
    layout = compile_copybook(CUSTOMER)
    assert (layout.name, layout.size, layout.variable, layout.code_page, layout.warnings) == (
        "CUSTOMER-RECORD",
        64,
        False,
        None,
        [],
    )
    assert [(c.name, c.source_type) for c in columns_of(layout)] == [
        ("CUST-ID", "integer"),
        ("CUST-NAME", "string"),
        ("BALANCE", "decimal(9,2)"),
        ("LIMIT-AMT", "decimal(7,2)"),
        ("ORDERS", "integer"),
        ("PHONE (1)", "string"),
        ("PHONE (2)", "string"),
        ("STATUS-CODE", "string"),
    ]  # FILLER holds no column; the 88 level holds no data


def test_free_format_and_a_copybook_that_starts_below_level_01() -> None:
    layout = compile_copybook("  05 CODE PIC X(2).\n  05 AMOUNT PIC 9(3)V9 COMP-3. *> packed\n")
    assert (layout.name, layout.size) == ("RECORD", 5)
    assert [c.name for c in columns_of(layout)] == ["CODE", "AMOUNT"]


def test_value_clauses_literals_and_periods_inside_them_are_skipped() -> None:
    layout = compile_copybook(
        "01 R.\n   05 A PIC X(4) VALUE 'A. B'.\n   05 B PIC 9 VALUE ZERO.\n   05 C PIC X VALUES 'X' 'Y'.\n"
    )
    assert [c.name for c in columns_of(layout)] == ["A", "B", "C"]
    assert layout.size == 6


def test_several_01_records_share_one_record_area() -> None:
    layout = compile_copybook(
        "01 HEADER-REC.\n 05 KIND PIC X.\n 05 RUN-DATE PIC X(8).\n01 DETAIL-REC.\n 05 KIND PIC X.\n 05 AMT PIC 9(5).\n"
    )
    assert (layout.name, layout.size) == ("HEADER-REC", 9)
    assert [c.name for c in columns_of(layout)] == ["HEADER-REC.KIND", "RUN-DATE", "DETAIL-REC.KIND", "AMT"]


def test_names_used_twice_are_qualified_and_a_filler_group_is_not_a_qualifier() -> None:
    layout = compile_copybook(ORDERS)
    names = [c.name for c in columns_of(layout)]
    assert names[:3] == ["ORDER-ID", "HOME-ADDRESS.CITY", "WORK-ADDRESS.CITY"]
    assert names[-6:] == ["SKU (1)", "QTY (1)", "SKU (2)", "QTY (2)", "SKU (3)", "QTY (3)"]
    assert (layout.size, layout.variable) == (46, True)  # OCCURS DEPENDING ON at its most
    filler = compile_copybook("01 R.\n 05 FILLER.\n  10 X PIC X.\n 05 G.\n  10 X PIC X.\n")
    assert [c.name for c in columns_of(filler)] == ["X", "G.X"]  # the FILLER group's X is the record's own


def test_nested_occurs_name_every_occurrence() -> None:
    layout = compile_copybook("01 R.\n 05 YEAR-DATA OCCURS 2.\n  10 MONTH-AMT PIC 9(3) OCCURS 3 TIMES.\n")
    assert layout.size == 18
    assert [c.name for c in columns_of(layout)][:4] == [
        "MONTH-AMT (1, 1)",
        "MONTH-AMT (1, 2)",
        "MONTH-AMT (1, 3)",
        "MONTH-AMT (2, 1)",
    ]


def test_usage_and_sign_are_inherited_from_the_group() -> None:
    layout = compile_copybook("01 R.\n 05 AMOUNTS COMP-3.\n  10 A PIC S9(5).\n  10 B PIC S9(3).\n")
    a, b = layout.record.children[0].children
    assert (a.kind, a.size, b.size) == ("packed", 3, 2)


def test_scaling_and_types() -> None:
    layout = compile_copybook(
        "01 R.\n 05 HUNDREDS PIC 9(3)PP.\n 05 RATE PIC SVPP99.\n 05 SMALL PIC S9(4) COMP-5.\n"
    )
    assert [c.source_type for c in columns_of(layout)] == ["decimal(5,0)", "decimal(4,4)", "integer"]
    assert layout.size == 3 + 2 + 2


def test_a_code_page_directive_in_a_comment() -> None:
    assert compile_copybook("      * DCS-CODEPAGE: CP500\n01 R PIC X.").code_page == "cp500"
    assert "code page" in layout_error("* DCS-CODEPAGE: CP1047\n01 R PIC X.")


def test_statements_that_are_not_data_descriptions_are_counted() -> None:
    layout = compile_copybook(
        "FD CUSTOMER-FILE RECORDING MODE F.\n01 R.\n 05 A PIC X SYNC.\n 05 B PIC X FOO.\n"
    )
    assert layout.warnings == [
        "SYNCHRONIZED is read without slack bytes (1)",
        "words the layout does not use are ignored (1)",
        "1 statement(s) of the copybook are not data descriptions and are ignored",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "no data description entries"),
        ("01 R.\n 05 A PIC X.\n 05 B REDEFINES ZZ PIC X.\n", "line 3: REDEFINES names no earlier item"),
        ("01 R PIC X.\n 05 A PIC X.\n", "line 1: a group cannot have a PICTURE"),
        ("01 R.\n 05 A.\n", "line 2: an elementary item has no PICTURE"),
        ("01 R.\n 05 A PIC X(0).\n", "line 2: a PICTURE repeat count is invalid"),
        ("01 R.\n 05 A PIC 9(39).\n", "line 2: a numeric PICTURE needs 1 to 38 digits"),
        ("01 R.\n 05 A PIC 9(19) COMP.\n", "line 2: a binary item has more than 18 digits"),
        ("01 R.\n 50 A PIC X.\n", "line 2: level 50 is not a data description level"),
        ("01 R.\n 05 A PIC X OCCURS 5 TO 2.\n", "line 2: OCCURS is out of range"),
        ("01 R.\n 05 A PIC X USAGE FOO.\n", "line 2: USAGE FOO is not supported"),
        ("01 R.\n 05 A PIC ZZ9 COMP-3.\n", "line 2: an edited PICTURE must be DISPLAY"),
        ("01 R.\n 05 A PIC 9 OCCURS.\n", "line 2: a clause is incomplete"),
    ],
)
def test_a_copybook_that_cannot_be_compiled_says_where(text: str, expected: str) -> None:
    assert expected in layout_error(text)


def test_compile_errors_never_quote_the_copybook() -> None:
    message = layout_error("01 SECRET-LAYOUT.\n 05 SALARY-OF-CEO PIC Q(5).\n")
    assert "SECRET" not in message and "SALARY" not in message and "Q(5)" not in message


# ================================================================================================ values
@pytest.mark.parametrize(
    ("digits", "negative", "scale", "expected"),
    [
        ("0012345", True, 2, "-123.45"),
        ("000", True, 2, "0.00"),
        ("5", False, 3, "0.005"),
        ("12", False, -2, "1200"),
        ("0000", False, 0, "0"),
    ],
)
def test_plain_decimals(digits: str, negative: bool, scale: int, expected: str) -> None:
    assert plain_decimal(digits, negative, scale) == expected


def item(pic: str, clauses: str = "") -> cb.Item:
    return compile_copybook(f"01 R.\n 05 V PIC {pic} {clauses}.\n").record.children[0]


@pytest.mark.parametrize(
    ("pic", "clauses", "text", "expected"),
    [
        ("S9(5)V99", "", "005000{", "500.00"),
        ("S9(5)V99", "", "001234J", "-123.41"),
        ("S9(5)V99", "", "0012345", "123.45"),
        ("S9(3)", "", "12r", "-122"),  # ASCII systems that write a minus as the 0x70 zone
        ("S9(3)", "SIGN LEADING SEPARATE", "-020", "-20"),
        ("S9(3)", "SIGN TRAILING SEPARATE", "020+", "20"),
        ("S9(3)", "SIGN LEADING", "J23", "-123"),
        ("9(4)", "", "  42", "42"),
        ("9(3)", "", "12C", "123"),  # an unsigned field written with a plus overpunch
        ("9(4)", "", "    ", None),
    ],
)
def test_zoned_decimals(pic: str, clauses: str, text: str, expected: str | None) -> None:
    assert cb.zoned(text, item(pic, clauses=clauses)) == expected


@pytest.mark.parametrize(
    ("text", "clauses"), [("12X", ""), ("1.5", ""), ("١٢٣", ""), ("*123", "SIGN LEADING SEPARATE")]
)
def test_text_that_is_not_a_zoned_decimal(text: str, clauses: str) -> None:
    with pytest.raises(InvalidValueError):
        cb.zoned(text, item("S9(3)", clauses))


@pytest.mark.parametrize(
    ("pic", "usage", "raw", "expected"),
    [
        ("S9(7)V99", "COMP-3", "001234567D", "-12345.67"),
        ("S9(7)V99", "COMP-3", "000000100C", "1.00"),
        ("9(3)", "COMP-3", "123F", "123"),
        ("S9(3)", "COMP-3", "4040", None),  # spaces where no amount was written
        ("S9(3)", "COMP-3", "0000", None),  # low-values
        ("S9(3)", "COMP-3", "2020", None),  # ASCII spaces
        ("9(4)", "COMP-6", "0123", "123"),
        ("S9(4)", "COMP", "FFFE", "-2"),
        ("9(4)V99", "COMP", "00003039", "123.45"),
        ("S9(18)", "BINARY", "8000000000000000", "-9223372036854775808"),
    ],
)
def test_packed_and_binary(pic: str, usage: str, raw: str, expected: str | None) -> None:
    layout = compile_copybook(f"01 R.\n 05 V PIC {pic} {usage}.\n")
    decoder = cb.Decoder(layout, [], "cp037", True)
    assert decoder.value(layout.record.children[0], bytes.fromhex(raw)) == expected


@pytest.mark.parametrize(("pic", "raw"), [("S9(7)V99", "12345678FF"), ("S9(3)", "1A3C"), ("S9(3)", "1234")])
def test_bytes_that_are_not_packed(pic: str, raw: str) -> None:
    with pytest.raises(InvalidValueError):
        cb.packed(bytes.fromhex(raw), item(pic, "COMP-3"))


def test_floating_point() -> None:
    assert ibm_float(bytes.fromhex("41100000")) == "1.0"
    assert ibm_float(bytes.fromhex("C2640000")) == "-100.0"
    assert ibm_float(bytes.fromhex("4110000000000000")) == "1.0"
    assert ibm_float(bytes.fromhex("00000000")) == "0.0"
    assert cb.ieee_float(struct.pack(">d", -2.5)) == "-2.5"


# ============================================================================================== framing
def test_a_fixed_length_ebcdic_file(tmp_path: Path) -> None:
    [table] = parse(tmp_path, ASHA + RAVI)
    assert table["name"] == "CUSTOMER-RECORD"
    assert table["locator"] == {
        "layout": "CUSTOMER-RECORD",
        "record_length": 64,
        "records": "fixed",
        "code_page": "cp037",
    }
    assert table["source_types"][:3] == ["integer", "string", "decimal(9,2)"]
    assert rows(table) == [
        {
            "CUST-ID": "123",
            "CUST-NAME": "ASHA RAO",
            "BALANCE": "-12345.67",
            "LIMIT-AMT": "500.00",
            "ORDERS": "42",
            "PHONE (1)": "9845000000",
            "PHONE (2)": "",
            "STATUS-CODE": "A",
            LOC: "record=1",
        },
        {
            "CUST-ID": "124",
            "CUST-NAME": "RAVI KUMAR",
            "BALANCE": "1.00",
            "LIMIT-AMT": "-123.41",
            "ORDERS": "7",
            "PHONE (1)": "8012345678",
            "PHONE (2)": "1",
            "STATUS-CODE": "I",
            LOC: "record=2",
        },
    ]
    assert table["warnings"] == []


def test_values_that_do_not_fit_their_picture_are_kept_as_hex_and_counted(tmp_path: Path) -> None:
    [table] = parse(tmp_path, ASHA + BAD)
    bad = rows(table)[1]
    assert (bad["CUST-ID"], bad["CUST-NAME"], bad["BALANCE"]) == ("x'F0F0F0F1F2E7'", "BAD", "x'12345678FF'")
    assert "LIMIT-AMT" not in bad  # spaces: no amount written
    assert table["warnings"] == [
        "1 value(s) of CUST-ID do not fit its PICTURE; they are kept as hex",
        "1 value(s) of BALANCE do not fit its PICTURE; they are kept as hex",
    ]


def test_variable_length_records_with_descriptor_words(tmp_path: Path) -> None:
    [table] = parse(tmp_path, rdw(ASHA, RAVI))
    assert table["locator"]["records"] == "rdw"
    assert [r["CUST-NAME"] for r in rows(table)] == ["ASHA RAO", "RAVI KUMAR"]


def test_a_descriptor_that_breaks_the_chain_ends_the_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cb, "RDW_PROBE", 2)
    tables = parse(tmp_path, rdw(ASHA, RAVI) + b"\x00\x02\xff\xff" + b"junk")
    assert [t["name"] for t in tables] == ["CUSTOMER-RECORD", "quarantined rows"]
    assert len(tables[0]["rows"]) == 2
    assert rows(tables[1]) == [
        {"reason": "invalid_record_descriptor", "bytes": "8", "hex": "x'0002FFFF6A756E6B'", LOC: "at=end"}
    ]


def test_a_last_partial_record_is_quarantined_not_dropped(tmp_path: Path) -> None:
    tables = parse(tmp_path, ASHA + RAVI + b"\xf1\xf2")
    assert [t["name"] for t in tables] == ["CUSTOMER-RECORD", "quarantined rows"]
    assert tables[0]["warnings"] == [
        "the file ends with 2 byte(s) that are not a whole record; they are counted in quarantined rows"
    ]
    assert rows(tables[1]) == [{"reason": "incomplete_record", "bytes": "2", "hex": "x'F1F2'", LOC: "at=end"}]


def test_a_text_file_with_occurs_depending_on_redefines_and_bytes_beyond_the_layout(tmp_path: Path) -> None:
    lines = [
        "0001PUNE  MUMBAI20261205" + "2" + "AAA+001" + "BBB-020",
        "0002DELHI       20261206" + "1" + "CCC+005",
        "0003CHENNAKOCHI 2026XX07" + "3" + "DDD+001EEE+002FFF+003GGGGG",
    ]
    [table] = parse(tmp_path, ("\r\n".join(lines) + "\r\n").encode(), ORDERS, TEXT)
    assert table["locator"] == {
        "layout": "ORDER-REC",
        "record_length": 46,
        "records": "lines",
        "code_page": "utf-8",
    }
    assert table["original_columns"][-1] == "_rest"
    first, second, third = rows(table)
    assert first == {
        "ORDER-ID": "1",
        "HOME-ADDRESS.CITY": "PUNE",
        "WORK-ADDRESS.CITY": "MUMBAI",
        "DATE-TEXT": "20261205",
        "YYYY": "2026",
        "MM": "12",
        "DD": "5",
        "LINE-COUNT": "2",
        "SKU (1)": "AAA",
        "QTY (1)": "1",
        "SKU (2)": "BBB",
        "QTY (2)": "-20",
        LOC: "line=1",
    }
    assert "SKU (2)" not in second and second["WORK-ADDRESS.CITY"] == ""
    assert (third["MM"], third["QTY (3)"], third["_rest"]) == ("x'5858'", "3", "GGGGG")
    assert table["warnings"] == [
        "1 value(s) of MM do not fit its PICTURE; they are kept as hex",
        "1 record(s) go on beyond the layout; those bytes are kept in _rest",
    ]


def test_padding_beyond_the_layout_is_not_data_and_short_lines_are_counted(tmp_path: Path) -> None:
    copybook = "01 R.\n 05 CODE PIC X(3).\n 05 AMT PIC 9(4).\n"
    [table] = parse(tmp_path, b"ABC0042          \nDEF0007\nGH\n", copybook, TEXT)
    assert "_rest" not in table["original_columns"]
    assert rows(table) == [
        {"CODE": "ABC", "AMT": "42", LOC: "line=1"},
        {"CODE": "DEF", "AMT": "7", LOC: "line=2"},
        {"CODE": "GH", LOC: "line=3"},
    ]
    assert table["warnings"] == ["1 record(s) are shorter than the layout; the missing bytes read as spaces"]


def test_utf8_text_a_byte_order_mark_and_windows_1252(tmp_path: Path) -> None:
    copybook = "01 R.\n 05 NAME PIC X(6).\n 05 N PIC 9.\n"
    [table] = parse(tmp_path, b"\xef\xbb\xbf" + "JOSÉ 1\nASHA  2\n".encode(), copybook, TEXT)
    assert table["locator"]["code_page"] == "utf-8"
    assert [(r["NAME"], r["N"]) for r in rows(table)] == [("JOSÉ", "1"), ("ASHA", "2")]
    [table] = parse(tmp_path, "JOSÉ  1\n".encode("cp1252"), copybook, TEXT)
    assert table["locator"]["code_page"] == "cp1252"
    assert rows(table)[0]["NAME"] == "JOSÉ"


def test_an_ascii_fixed_length_file_without_line_breaks(tmp_path: Path) -> None:
    copybook = "01 R.\n 05 CODE PIC X(3).\n 05 PCT PIC X(4).\n"
    [table] = parse(
        tmp_path, b"ABC%10 DEF%20 ", copybook, TEXT
    )  # 0x25 is "%" in ASCII, a line feed in EBCDIC
    assert table["locator"]["records"] == "fixed"
    assert [r["PCT"] for r in rows(table)] == ["%10", "%20"]


def test_an_ebcdic_text_file_one_record_a_line(tmp_path: Path) -> None:
    copybook = "01 R.\n 05 CODE PIC X(3).\n 05 AMT PIC S9(3).\n"
    data = ebcdic("ABC12J") + b"\x25" + ebcdic("DEF004") + b"\x15"
    [table] = parse(tmp_path, data, copybook, SniffResult("ebcdic-text", MIME["ebcdic-text"], "txt", None))
    assert (table["locator"]["records"], table["locator"]["code_page"]) == ("lines", "cp037")
    assert [(r["CODE"], r["AMT"]) for r in rows(table)] == [("ABC", "-121"), ("DEF", "4")]


def test_the_copybook_names_the_code_page(tmp_path: Path) -> None:
    copybook = "      * DCS-CODEPAGE: CP500\n01 R.\n 05 TAG PIC X(4).\n"
    [table] = parse(tmp_path, "A[1]".encode("cp500"), copybook)
    assert table["locator"]["code_page"] == "cp500"
    assert rows(table)[0]["TAG"] == "A[1]"


def test_floats_national_and_edited_items(tmp_path: Path) -> None:
    copybook = (
        "01 R.\n 05 F4 COMP-1.\n 05 F8 COMP-2.\n 05 NAME PIC N(3).\n 05 SHOWN PIC ZZ9.99-.\n 05 FLAG PIC X.\n"
    )
    record = bytes.fromhex("41100000") + bytes.fromhex("C264000000000000") + "Rāo".encode("utf-16-be")
    record += ebcdic(" 12.50-") + ebcdic("Y")
    [table] = parse(tmp_path, record, copybook)
    assert rows(table)[0] == {
        "F4": "1.0",
        "F8": "-100.0",
        "NAME": "Rāo",
        "SHOWN": "12.50-",
        "FLAG": "Y",
        LOC: "record=1",
    }
    ascii_ = struct.pack(">f", 1.5) + struct.pack(">d", -2.5) + "Rāo".encode("utf-16-be") + b"  0.00 " + b"N"
    assert rows(parse(tmp_path, ascii_, copybook, TEXT)[0])[0]["F8"] == "-2.5"


def test_trailing_low_values_pad_a_text_field_like_spaces(tmp_path: Path) -> None:
    copybook = "01 R.\n 05 NAME PIC X(6).\n 05 N PIC 9.\n"
    [table] = parse(
        tmp_path,
        ebcdic("ABC") + b"\x00\x00\x00" + ebcdic("1") + ebcdic("A") + b"\x00" + ebcdic("B   2"),
        copybook,
    )
    assert [(r["NAME"], r["N"]) for r in rows(table)] == [("ABC", "1"), ("A\x00B", "2")]  # only trailing ones


def test_an_invalid_counter_reads_the_most_occurrences(tmp_path: Path) -> None:
    copybook = "01 R.\n 05 N PIC 9.\n 05 V PIC X OCCURS 0 TO 2 DEPENDING ON N.\n"
    [table] = parse(tmp_path, b"1A\nXBC\n", copybook, TEXT)
    assert rows(table) == [
        {"N": "1", "V (1)": "A", LOC: "line=1"},
        {"N": "x'58'", "V (1)": "B", "V (2)": "C", LOC: "line=2"},
    ]


# ================================================================================================ refusals
def test_without_its_copybook_the_file_is_not_read(tmp_path: Path) -> None:
    (tmp_path / "data.dat").write_bytes(ASHA)
    with pytest.raises(ParseError) as caught:
        list(CopybookParser().parse(ParseSource(tmp_path / "data.dat", BINARY)))
    assert caught.value.reason == UNSUPPORTED_FORMAT


def test_a_copybook_that_cannot_be_compiled_quarantines_the_file(tmp_path: Path) -> None:
    error = fails(tmp_path, ASHA, "01 SECRET.\n 05 A PIC Q.\n")
    assert error.reason == CORRUPT_FILE
    assert (
        error.detail
        == "the copybook cannot be compiled (line 2: the PICTURE has symbols that are not supported)"
    )


def test_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert fails(tmp_path, ASHA, "01 R.\n 05 A PIC X OCCURS 20000.\n").reason == TOO_MANY_COLUMNS
    assert fails(tmp_path, b"\xf1\xf2", sniffed=BINARY).reason == NO_TABLES_FOUND  # not one whole record
    monkeypatch.setattr(cb, "COPYBOOK_LIMIT", 64)
    assert fails(tmp_path, ASHA).reason == STRUCTURE_TOO_COMPLEX
    utf16 = SniffResult("text", MIME["text"], "txt", "utf-16-le")
    monkeypatch.setattr(cb, "COPYBOOK_LIMIT", 1024 * 1024)
    assert fails(tmp_path, "AB\n".encode("utf-16-le"), "01 R PIC XX.", utf16).reason == UNSUPPORTED_FORMAT


# ================================================================================================ routing
def test_a_copybook_is_never_chosen_by_sniffing_and_a_cpy_file_is_a_companion() -> None:
    registry = default_registry()
    assert "copybook" in registry.names
    assert registry.get("copybook").detect(BINARY) == 0.0
    for sniffed in (BINARY, SniffResult("ebcdic-text", MIME["ebcdic-text"], "dat", None)):
        assert registry.choose(sniffed) is None
    cpy = sniff(BytesSource(CUSTOMER.encode()), ".cpy")
    assert cpy.format == "copybook"
    assert route_decision(cpy, registry).reason == UNSUPPORTED_FORMAT
