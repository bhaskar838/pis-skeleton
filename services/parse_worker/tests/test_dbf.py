"""dBase, FoxPro and Clipper tables (P1-T6a): one table per .dbf, memo files, code pages and Visual FoxPro types."""

from __future__ import annotations

import json
import os
import struct
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats import dbf as dbf_module
from parse_worker.formats.dbf import DbfParser
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import DbfField, make_dbf, make_dbt, make_fpt, snapshot

CORPUS = Path(__file__).parent / "corpus" / "dbf"
NL = "\n"
F = DbfField
DBF = SniffResult("dbf", "application/x-dbf", "dbf")


def write(tmp_path: Path, data: bytes, memo: bytes | None = None, suffix: str = ".fpt") -> ParseSource:
    path = tmp_path / "input"
    path.write_bytes(data)
    memo_path = None
    if memo is not None:
        memo_path = tmp_path / f"memo{suffix}"
        memo_path.write_bytes(memo)
    return ParseSource(path, DBF, memo_path)


def table(tmp_path: Path, data: bytes, memo: bytes | None = None, suffix: str = ".fpt") -> dict[str, Any]:
    (only,) = snapshot(DbfParser().parse(write(tmp_path, data, memo, suffix)))
    return only


def values(t: dict[str, Any]) -> list[list[Any]]:
    return [list(r.values()) for r in t["rows"]]


def fails(tmp_path: Path, data: bytes) -> ParseError:
    with pytest.raises(ParseError) as caught:
        table(tmp_path, data)
    return caught.value


def memo_ref(index: int) -> bytes:
    return str(index).rjust(10).encode()


# --------------------------------------------------------------------------------------------- dBase III
CUSTOMERS = [
    F("NAME", "C", 20),
    F("CITY", "C", 12),
    F("BALANCE", "N", 10, 2),
    F("SINCE", "D", 8),
    F("OK", "L", 1),
]


def test_a_dbase_table_with_padding_removed_and_iso_dates(tmp_path: Path) -> None:
    data = make_dbf(
        CUSTOMERS,
        [
            [b"Asha Traders", "Pune".encode("cp1252"), b"   1234.50", b"20240105", b"T"],
            ["Café Ganesh".encode("cp1252"), b"  Nashik", b"     -0.01", b"19991231", b"f"],
            [b"", b"", b"", b"        ", b"?"],
            [b"Gone", b"x", b"1", b"20200101", b"Y"],
            [b"Ravi", b"Agra", b"**********", b"2024ab01", b"x"],
        ],
        language_driver=0x03,  # cp1252
        deleted=[3],
    )
    t = table(tmp_path, data)
    assert t["name"] == "data" and t["locator"] == {}
    assert t["columns"] == ["NAME", "CITY", "BALANCE", "SINCE", "OK"]
    assert t["source_types"] == ["C(20)", "C(12)", "N(10,2)", "D", "L"]
    assert values(t) == [
        ["Asha Traders", "Pune", "1234.50", "2024-01-05", "true", "record=1"],
        ["Café Ganesh", "  Nashik", "-0.01", "1999-12-31", "false", "record=2"],
        [None, None, None, None, None, "record=3"],
        ["Ravi", "Agra", None, "2024ab01", "x", "record=5"],  # record 4 is deleted, numbers keep counting
    ]
    assert t["warnings"] == [
        "1 deleted records were left out",
        "1 numbers were too wide for their field (shown as ***) and are empty",
        "2 dates, times or yes/no values are not valid; they are kept as written",
    ]


def test_a_long_character_field_keeps_the_high_byte_of_its_size(tmp_path: Path) -> None:
    text = ("x" * 299 + "y").encode()
    t = table(tmp_path, make_dbf([F("NOTE", "C", 300)], [[text]], version=0x30, language_driver=0x03))
    assert t["source_types"] == ["C(300)"] and t["rows"][0]["NOTE"] == text.decode()


def test_record_counts_end_marks_and_unknown_markers(tmp_path: Path) -> None:
    fields = [F("A", "C", 3)]
    rows = [[b"one"], [b"two"], [b"six"]]
    # The header says two records: a third one after them is not read.
    assert [r["A"] for r in table(tmp_path, make_dbf(fields, rows, count=2))["rows"]] == ["one", "two"]
    # A zero count (some writers never fill it in) reads up to the end mark.
    assert len(table(tmp_path, make_dbf(fields, rows, count=0))["rows"]) == 3
    # No end mark and a record cut short: what is whole is read.
    cut = make_dbf(fields, rows, end_mark=False)[:-2]
    assert [r["A"] for r in table(tmp_path, cut)["rows"]] == ["one", "two"]
    # A record whose marker is neither live nor deleted is left out and counted.
    data = bytearray(make_dbf(fields, rows))
    data[data.index(b" two") : data.index(b" two") + 1] = b"#"
    t = table(tmp_path, bytes(data))
    assert [r["__dcs_source_locator"] for r in t["rows"]] == ["record=1", "record=3"]
    assert t["warnings"] == ["1 records with an unknown marker were left out"]


def test_large_tables_come_in_several_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dbf_module, "MAX_BATCH_ROWS", 3)
    monkeypatch.setattr(dbf_module, "READ_BYTES", 10)  # several reads too
    rows = [[str(i).encode()] for i in range(10)]
    tables = DbfParser().parse(write(tmp_path, make_dbf([F("N", "N", 4)], rows)))
    t = next(tables)
    batches = list(t.batches)  # before asking for another table, as the Bronze writer does
    assert next(tables, None) is None
    assert [b.num_rows for b in batches] == [3, 3, 3, 1]
    assert [v for b in batches for v in b.column(0).to_pylist()] == [str(i) for i in range(10)]


# ------------------------------------------------------------------------------------------------- memos
def test_foxpro_memos_text_and_pictures(tmp_path: Path) -> None:
    memo, (text, picture, empty) = make_fpt(
        [(1, "Line one\r\nदूसरी".encode()), (0, bytes([0, 1, 2, 255])), (1, b"")], block=32
    )
    fields = [F("NAME", "C", 8), F("NOTE", "M", 10), F("PIC", "G", 10)]
    data = make_dbf(
        fields,
        [[b"a", memo_ref(text), memo_ref(picture)], [b"b", memo_ref(empty), b""], [b"c", b"", b"0"]],
        version=0xF5,
        language_driver=0x00,
    )
    t = table(tmp_path, data, memo)
    assert values(t) == [
        ["a", "Line one\r\nदूसरी", "base64:AAEC/w==", "record=1"],
        ["b", "", None, "record=2"],
        ["c", None, None, "record=3"],
    ]
    # No declared code page, and the text memo is the only non-ASCII text: it decides, and the guess is reported.
    assert t["warnings"] == ["the table does not declare its code page; its text was read as utf-8"]


def test_a_binary_memo_in_a_text_column_stays_binary(tmp_path: Path) -> None:
    memo, (picture,) = make_fpt([(0, b"\x89PNG")])
    data = make_dbf([F("NOTE", "M", 4)], [[struct.pack("<I", picture)]], version=0x30)
    assert table(tmp_path, data, memo)["rows"][0]["NOTE"] == "base64:iVBORw=="


@pytest.mark.parametrize("dbase4", [False, True], ids=["dbase3", "dbase4"])
def test_dbase_memo_files(tmp_path: Path, dbase4: bool) -> None:
    memo, (first, second) = make_dbt([b"Ledger notes", "Zweite Zeile ü".encode("cp1252")], dbase4=dbase4)
    data = make_dbf(
        [F("NOTE", "M", 10)],
        [[memo_ref(first)], [memo_ref(second)]],
        version=0x8B if dbase4 else 0x83,
        language_driver=0x57,
    )
    t = table(tmp_path, data, memo, ".dbt")
    assert [r["NOTE"] for r in t["rows"]] == ["Ledger notes", "Zweite Zeile ü"]


def test_a_dbase_iii_memo_without_an_end_mark_ends_with_the_file(tmp_path: Path) -> None:
    memo = bytes(512) + b"no end mark here"
    data = make_dbf([F("NOTE", "M", 10)], [[memo_ref(1)]], version=0x83)
    assert table(tmp_path, data, memo, ".dbt")["rows"][0]["NOTE"] == "no end mark here"


def test_a_missing_memo_file_is_explained(tmp_path: Path) -> None:
    data = make_dbf([F("NOTE", "M", 10)], [[memo_ref(8)], [b""], [memo_ref(9)]], version=0xF5)
    t = table(tmp_path, data)
    assert [r["NOTE"] for r in t["rows"]] == [None, None, None]
    assert t["warnings"] == [
        "2 memo values are empty: the table's memo file (.fpt or .dbt) did not come with it. Upload the table and"
        " its memo file together in one zip archive"
    ]


def test_memo_pointers_that_lead_nowhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    memo, (ok, big) = make_fpt([(1, b"fine"), (1, b"x" * 100)])
    truncated = memo + struct.pack(">II", 1, 50) + b"short"
    monkeypatch.setattr(dbf_module, "MEMO_LIMIT", 64)
    data = make_dbf(
        [F("NOTE", "M", 10)],
        [[memo_ref(ok)], [memo_ref(big)], [memo_ref(9999)], [b"12ab"], [memo_ref(len(memo) // 64)]],
        version=0xF5,
    )
    t = table(tmp_path, data, truncated)
    assert [r["NOTE"] for r in t["rows"]] == ["fine", None, None, None, None]
    assert t["warnings"] == ["4 memo values could not be read from the memo file and are empty"]


def test_memo_limits_in_dbase_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dbf_module, "MEMO_LIMIT", 600)
    dbase3 = bytes(512) + b"y" * 2000  # no end mark within the limit
    data = make_dbf([F("NOTE", "M", 10)], [[memo_ref(1)]], version=0x83)
    assert table(tmp_path, data, dbase3, ".dbt")["rows"][0]["NOTE"] is None
    dbase4, (index,) = make_dbt([b"z" * 700], dbase4=True)
    data = make_dbf([F("NOTE", "M", 10)], [[memo_ref(index)]], version=0x8B)
    assert table(tmp_path, data, dbase4, ".dbt")["rows"][0]["NOTE"] is None


def test_the_memo_kind_follows_the_table_when_the_name_says_nothing(tmp_path: Path) -> None:
    memo, (index,) = make_fpt([(1, b"by version")])
    data = make_dbf([F("NOTE", "M", 10)], [[memo_ref(index)]], version=0xF5)
    assert table(tmp_path, data, memo, ".bin")["rows"][0]["NOTE"] == "by version"
    zero_block = bytearray(make_fpt([])[0])
    zero_block[6:8] = b"\x00\x00"  # SET BLOCKSIZE TO 0: one-byte blocks
    zero_block += struct.pack(">II", 1, 3) + b"abc"
    data = make_dbf([F("NOTE", "M", 10)], [[memo_ref(512)]], version=0xF5)
    assert table(tmp_path, data, bytes(zero_block))["rows"][0]["NOTE"] == "abc"


# ----------------------------------------------------------------------------------------- Visual FoxPro
def test_visual_foxpro_types_and_null_flags(tmp_path: Path) -> None:
    fields = [
        F("ID", "I", 4),
        F("QTY", "N", 6, 0, flags=0x02),  # nullable
        F("PRICE", "Y", 8),
        F("WHEN", "T", 8, flags=0x02),
        F("RATE", "B", 8, 2),
        F("NOTE", "V", 10, flags=0x02),  # varchar, nullable: varlength bit, then null bit
        F("CODE", "Q", 6),
        F("AUTO", "+", 4),
        F("_NullFlags", "0", 1, flags=0x05),
    ]

    def datetime_bytes(jd: int, ms: int) -> bytes:
        return struct.pack("<II", jd, ms)

    # bits: QTY null 0, WHEN null 1, NOTE varlength 2 / null 3, CODE varlength 4
    rows = [
        [
            struct.pack("<i", -7),
            b"    12",
            struct.pack("<q", 123400),
            datetime_bytes(2460315, 34_200_000),  # 2024-01-05 09:30
            struct.pack("<d", 0.1),
            b"hello".ljust(9, b"\x00") + bytes([5]),
            b"\x01\x02".ljust(5, b"\x00") + bytes([2]),
            struct.pack("<i", 1),
            bytes([0b10100]),  # NOTE and CODE shorter than their fields
        ],
        [
            struct.pack("<i", 2147483647),
            b"      ",
            struct.pack("<q", -5),
            datetime_bytes(2460315, 1_500),
            struct.pack("<d", 1e20),
            b"full width",
            b"abcdef",
            struct.pack("<i", 2),
            bytes([0b01011]),  # QTY null, WHEN null, NOTE null
        ],
        [
            struct.pack("<i", 0),
            b"     0",
            struct.pack("<q", 0),
            bytes(8),  # day 0: no value
            struct.pack("<d", -0.5),
            b"".ljust(10, b"\x00"),
            b"".ljust(6, b"\x00"),
            struct.pack("<i", 3),
            bytes([0b10100]),  # empty varchar and varbinary
        ],
    ]
    data = make_dbf(fields, rows, version=0x32, language_driver=0x03)
    t = table(tmp_path, data)
    assert t["columns"] == ["ID", "QTY", "PRICE", "WHEN", "RATE", "NOTE", "CODE", "AUTO"]  # _NullFlags hidden
    assert t["source_types"] == ["I", "N(6,0)", "Y", "T", "B", "V(10)", "Q(6)", "+"]
    assert values(t) == [
        ["-7", "12", "12.3400", "2024-01-05T09:30:00", "0.1", "hello", "base64:AQI=", "1", "record=1"],
        ["2147483647", None, "-0.0005", None, "1e+20", None, "base64:YWJjZGVm", "2", "record=2"],
        ["0", "0", "0.0000", None, "-0.5", "", "base64:", "3", "record=3"],
    ]


def test_datetimes_with_milliseconds_and_invalid_ones(tmp_path: Path) -> None:
    rows = [
        [struct.pack("<II", 2460315, 1_500)],
        [struct.pack("<II", 2460315, 90_000_000)],  # past the end of the day
        [struct.pack("<II", 9_999_999, 0)],  # beyond year 9999
        [b"        "],
    ]
    t = table(tmp_path, make_dbf([F("WHEN", "T", 8)], rows, version=0x30))
    assert [r["WHEN"] for r in t["rows"]] == ["2024-01-05T00:00:01.500", None, None, None]
    assert t["warnings"] == ["2 dates, times or yes/no values are not valid; they are kept as written"]


def test_varchar_without_null_flags_is_trimmed_like_character(tmp_path: Path) -> None:
    t = table(
        tmp_path, make_dbf([F("V", "V", 6), F("O", "O", 8)], [[b"ab", struct.pack("<d", 2.5)]], version=0x30)
    )
    assert values(t) == [["ab", "2.5", "record=1"]]


def test_fields_of_unknown_type_come_through_as_bytes(tmp_path: Path) -> None:
    t = table(tmp_path, make_dbf([F("X", "X", 3)], [[b"\x00\x01\x02"]], version=0x30))
    assert t["rows"][0]["X"] == "base64:AAEC"


def test_a_dbase_binary_memo_field(tmp_path: Path) -> None:
    memo, (index,) = make_dbt([b"\x00\xffraw"], dbase4=True)
    data = make_dbf([F("BLOB", "B", 10)], [[memo_ref(index)]], version=0x8B)
    assert table(tmp_path, data, memo, ".dbt")["rows"][0]["BLOB"] == "base64:AP9yYXc="


# --------------------------------------------------------------------------------------------- code pages
def test_a_declared_code_page_is_used(tmp_path: Path) -> None:
    data = make_dbf([F("NAME", "C", 12)], [["Москва".encode("cp866")]], language_driver=0x26)
    t = table(tmp_path, data)
    assert t["rows"][0]["NAME"] == "Москва" and t["warnings"] == []


def test_an_undeclared_code_page_is_detected_and_named(tmp_path: Path) -> None:
    text = "Société Générale, Zürich, Málaga".encode("cp1252")
    data = make_dbf([F("NAME", "C", 40), F("NOTE", "C", 40)], [[text, b"plain"]] * 5, language_driver=0x00)
    t = table(tmp_path, data)
    assert t["rows"][0]["NAME"] == "Société Générale, Zürich, Málaga"
    assert t["warnings"] == ["the table does not declare its code page; its text was read as cp1252"]


def test_utf8_text_in_an_undeclared_table(tmp_path: Path) -> None:
    data = make_dbf([F("NAME", "C", 40)], [["राम ट्रेडर्स".encode()]], language_driver=0x00)
    t = table(tmp_path, data)
    assert t["rows"][0]["NAME"] == "राम ट्रेडर्स"
    assert t["warnings"] == ["the table does not declare its code page; its text was read as utf-8"]


def test_text_memos_count_when_the_code_page_is_detected(tmp_path: Path) -> None:
    memo, (index,) = make_fpt([(1, "Livraison à Genève, réglée en espèces".encode("cp1252"))])
    fields = [F("CODE", "C", 4), F("NOTE", "M", 10)]
    data = make_dbf(fields, [[b"A1", memo_ref(index)]], version=0xF5, language_driver=0)
    t = table(tmp_path, data, memo)
    assert t["rows"][0]["NOTE"] == "Livraison à Genève, réglée en espèces"
    assert t["warnings"] == ["the table does not declare its code page; its text was read as cp1252"]


def test_the_last_value_of_the_table_counts_for_detection(tmp_path: Path) -> None:
    city = "Genève".encode("cp1252")
    data = make_dbf([F("CODE", "C", 4), F("CITY", "C", 12)], [[b"A1", city]], language_driver=0)
    t = table(tmp_path, data)
    assert t["rows"][0]["CITY"] == "Genève"
    assert t["warnings"] == ["the table does not declare its code page; its text was read as cp1252"]


def test_a_long_memo_is_sampled_without_cutting_a_character() -> None:
    sample = dbf_module._memo_sample
    words = ("खाता बही " * 1000).encode()  # three-byte characters, spaces between words
    cut = sample(words)
    assert len(cut) <= dbf_module.SAMPLE_MEMO and cut.endswith(b" ")
    cut.decode()
    unbroken = ("खाता" * 2000).encode()  # no word ends in reach
    cut = sample(unbroken)
    assert len(cut) <= dbf_module.SAMPLE_MEMO
    cut.decode()
    assert sample(b"short") == b"short"
    assert sample(b"\x81" * 5000) == b"\x81" * dbf_module.SAMPLE_MEMO  # no word end, no UTF-8 lead byte


def test_bytes_the_declared_code_page_cannot_show_are_replaced_and_counted(tmp_path: Path) -> None:
    data = make_dbf([F("NAME", "C", 4)], [[b"a\x81b"], [b"ok"]], language_driver=0x03)  # 0x81 is not cp1252
    t = table(tmp_path, data)
    assert [r["NAME"] for r in t["rows"]] == ["a�b", "ok"]
    assert t["warnings"] == ["1 text values had bytes the code page cannot show; they were replaced"]


def test_field_names_are_decoded_in_the_code_page(tmp_path: Path) -> None:
    data = make_dbf([F("NAME", "C", 4)], [[b"x"]], language_driver=0x03)
    raw = bytearray(data)
    raw[32:36] = "PRÉS".encode("cp1252")
    assert table(tmp_path, bytes(raw))["original_columns"] == ["PRÉS"]


# ------------------------------------------------------------------------------------------- broken files
def damaged(data: bytes, offset: int, value: bytes) -> bytes:
    out = bytearray(data)
    out[offset : offset + len(value)] = value
    return bytes(out)


BASE = make_dbf([F("A", "C", 3), F("N", "I", 4)], [[b"abc", struct.pack("<i", 1)]], version=0x30)


@pytest.mark.parametrize(
    ("data", "detail"),
    [
        (BASE[:20], "the dBase header is cut short"),
        (damaged(BASE, 8, struct.pack("<H", 60_000)), "the dBase header's sizes do not fit the file"),
        (damaged(BASE, 10, struct.pack("<H", 0)), "the dBase header's sizes do not fit the file"),
        (damaged(BASE, 10, struct.pack("<H", 5)), "the dBase fields do not fit the record size"),
        (damaged(BASE, 32 + 32 + 16, bytes([2])), "a dBase field has a size its type does not allow"),
        (damaged(BASE, 96, b" "), "the dBase field list does not end inside the header"),
        (
            damaged(BASE, 8, struct.pack("<H", 32 + 32 + 10)),
            "the dBase field list does not end inside the header",
        ),
        (damaged(BASE, 32, b"\x0d"), "the dBase table has no fields"),
        # Found by the damaged-file fuzzer (P1-T14): a Visual FoxPro double that is not 8 bytes reached struct.
        (
            make_dbf([F("A", "C", 3), F("D", "B", 10)], [[b"abc", bytes(10)]], version=0x30),
            "a dBase field has a size its type does not allow",
        ),
    ],
    ids=[
        "short",
        "header-past-end",
        "no-record",
        "record-too-small",
        "bad-size",
        "no-end",
        "cut-list",
        "no-fields",
        "vfp-double-size",
    ],
)
def test_broken_headers(tmp_path: Path, data: bytes, detail: str) -> None:
    err = fails(tmp_path, data)
    assert (err.reason, err.detail) == (CORRUPT_FILE, detail)


@pytest.mark.parametrize("version", [0x04, 0x8C])
def test_dbase_7_is_an_unsupported_format_not_misread(tmp_path: Path, version: int) -> None:
    err = fails(tmp_path, damaged(BASE, 0, bytes([version])))
    assert (err.reason, err.detail) == (UNSUPPORTED_FORMAT, "dBase 7 tables are not read yet")


def test_null_flags_too_short_for_the_nullable_fields(tmp_path: Path) -> None:
    fields = [F(f"N{i}", "N", 2, flags=0x02) for i in range(9)] + [F("_NullFlags", "0", 1, flags=0x05)]
    err = fails(tmp_path, make_dbf(fields, [], version=0x30))
    assert err.reason == CORRUPT_FILE and "null flags" in err.detail


def test_too_many_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dbf_module, "MAX_COLUMNS", 2)
    err = fails(tmp_path, make_dbf([F(f"C{i}", "C", 1) for i in range(3)], [[b"a", b"b", b"c"]]))
    assert err.reason == TOO_MANY_COLUMNS


def test_details_never_quote_the_file(tmp_path: Path) -> None:
    data = damaged(make_dbf([F("SECRET", "C", 9)], [[b"SECRET123"]]), 10, struct.pack("<H", 3))
    err = fails(tmp_path, data)
    assert "SECRET" not in err.detail


def test_registry_routes_dbf() -> None:
    parser = default_registry().choose(DBF)
    assert parser is not None and parser.name == "dbf"
    assert DbfParser().detect(SniffResult("csv", "text/csv")) == 0.0


# ------------------------------------------------------------------------------------------------ golden corpus
@pytest.mark.parametrize("path", sorted(CORPUS.glob("*.dbf")), ids=lambda p: p.name)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus table (with its memo file, if it has one); compare with
    ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites the snapshots (review the diff)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "dbf"
    local = tmp_path / "input"
    local.write_bytes(data)
    memo = next((p for p in (path.with_suffix(".fpt"), path.with_suffix(".dbt")) if p.exists()), None)
    got = snapshot(parser.parse(ParseSource(local, sniffed, memo)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
