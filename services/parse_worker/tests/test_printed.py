"""Printed reports (P5-T5d, ADR-0168 §7): a printer's codes, telling a report from other text, its tables, the golden
corpus, and reports printed at random and read back."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from parse_worker.contracts import CORRUPT_FILE, NO_TABLES_FOUND, TOO_MANY_COLUMNS, SniffResult
from parse_worker.formats import ParseError, ParseSource, default_registry
from parse_worker.formats.printed import MAX_LINE, PrintedParser
from parse_worker.printout import Codes, is_rule, looks_printed, spans, typed, without_codes
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "printed"
NL = chr(10)
LOCATOR = "__dcs_source_locator"


def read(
    text: str | bytes, *, ext: str = ".prn", parser: PrintedParser | None = None, told: bool = False
) -> list[dict[str, Any]]:
    """The report's tables. ``told``: whether the sniffer must know it for a report itself."""
    data = text.encode() if isinstance(text, str) else text
    sniffed = sniff(BytesSource(data), ext) if told else SniffResult("printed", "text/plain", ext, None, [])
    assert sniffed.format == "printed"
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / "input"
        local.write_bytes(data)
        return snapshot((parser or PrintedParser()).parse(ParseSource(local, sniffed)))


def rows(table: dict[str, Any]) -> list[list[str | None]]:
    return [[value for name, value in row.items() if name != LOCATOR] for row in table["rows"]]


def aside(tables: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [
        (row["reason"], row["text"]) for t in tables if t["name"] == "quarantined rows" for row in t["rows"]
    ]


# --------------------------------------------------------------------------------------------------- printer's codes
@pytest.mark.parametrize(
    ("code", "what"),
    [
        (b"\x1b@", "reset"),
        (b"\x1bE", "bold"),
        (b"\x1bC\x42", "66 lines a page"),
        (b"\x1bC\x00\x0c", "twelve inches a page"),
        (b"\x1b3\x0a", "line spacing whose parameter is a line feed"),
        (b"\x1bD\x08\x10\x18\x00", "tab stops"),
        (b"\x1bX\x01\x02\x03", "a pitch and a size"),
        (b"\x1b$\x0a\x0d", "a place across the paper"),
        (b"\x1bK\x03\x00\x0a\x0c\x1b", "a picture of three bytes"),
        (b"\x1b*\x21\x02\x00\x01\x02\x03\x04\x05\x06", "a picture of two columns, three bytes each"),
        (b"\x1b(t\x03\x00\x01\x02\x03", "a character table"),
        (b"\x1b&l1o2A", "PCL: paper and side"),
        (b"\x1b(s0p16.67h8.5v0s0b0T", "PCL: a font"),
        (b"\x1b*b3W\x0a\x0c\x1b", "PCL: a picture of three bytes"),
        (b"\x1b%-12345X", "PJL"),
        (b"\x1b[1;31m", "a terminal's colour"),
        (b"\x0f\x12\x0e\x14", "small, not small, wide, not wide"),
        (b"\x07\x00\x11\x7f", "bytes that print nothing"),
    ],
)
def test_a_printers_codes_go_and_the_text_stays(code: bytes, what: str) -> None:
    assert without_codes(b"Bill" + code + b" No\r\n\f")[0] == b"Bill No\r\n\f", what


def test_a_code_that_says_a_picture_follows_where_lines_of_text_do_is_not_believed() -> None:
    lines = b"".join(b"line %d of the report\r\n" % n for n in range(40))
    assert without_codes(b"\x1bK\xff\x02" + lines)[0].endswith(lines[-200:])


_PARTS = [
    *(
        b"\x1b@",
        b"\x1bC\x00\x0c",
        b"\x1bD\x08\x10\x00",
        b"\x1bK\x04\x00\x1b\x0a\x0c\x00",
        b"\x1b&l1o2A",
        b"\x0f",
    ),
    *(b"\x1b*b5W\x01\x02\x03\x04\x05", b"\x1b%-12345X", b"\x1b[0m", b"Bill No ", b"1,250.00\r\n"),
]


@settings(max_examples=150, deadline=None)
@given(
    st.lists(
        st.sampled_from(_PARTS),
        max_size=12,
    ),
    st.integers(1, 9),
)
def test_codes_cut_by_the_end_of_a_piece_are_the_same_codes(parts: list[bytes], size: int) -> None:
    data = b"".join(parts)
    codes = Codes()
    pieces = [codes.feed(data[at : at + size]) for at in range(0, len(data), size)]
    whole, taken = without_codes(data)
    assert b"".join([*pieces, codes.feed(b"", final=True)]) == whole
    assert (codes.found, codes.stray) == (taken.found, taken.stray)


def test_lines_typed_twice_and_tabs_read_as_they_look() -> None:
    assert typed("TOTAL\rTOTAL   \r_____") == "TOTAL"
    assert typed("T\bTO\bO") == "TO"
    assert typed("a\tb") == "a       b"
    assert typed("Amount\r        Tax") == "Amount  Tax"


def test_rules_and_what_stands_on_a_line() -> None:
    for rule in ("-----", "=====  ====", "+----+-----+", "├────┼────┤", "* * * *****"):
        assert is_rule(rule), rule
    for line in ("- - -", "--", "Rs. ----- only", "|  |  |", ""):
        assert not is_rule(line), line
    assert spans("Bill No   Party  | Amount") == [(0, 7, "Bill No"), (10, 15, "Party"), (19, 25, "Amount")]


# ------------------------------------------------------------------------------------------- telling it from other text
REPORT = """SHREE GANESH TRADERS
----------------------------------------
Bill No   Party                   Amount
----------------------------------------
S-0001    HOTEL DECCAN          1,250.00
S-0002    CAFE GOODLUCK           480.50
S-0003    SAI KRUPA STORES         90.00
----------------------------------------
"""


@pytest.mark.parametrize("ext", [".prn", ".txt", ".lst", None])
def test_a_report_is_known_by_its_lines_not_its_name(ext: str | None) -> None:
    assert sniff(BytesSource(REPORT.encode()), ext).format == "printed"
    assert sniff(BytesSource(b"\x1b@\x0f" + REPORT.encode() + b"\x0c"), ext).format == "printed"


@pytest.mark.parametrize(
    "text",
    [
        "Name,City,Amount\nHotel Deccan, Pune,100\nCafe Goodluck, Pune,200\nSai, Nashik,300\n",
        "Name\tCity\tAmount\nHotel\tPune\t100\nCafe\tPune\t200\nSai\tNashik\t300\n",
        "id|name|amount\n1|Hotel|100\n2|Cafe|200\n3|Sai|300\n",
        "Dear Sir,\n\nWe thank you for your order of 12 April 2025.  The goods were sent by road.\n\nThe Manager\n",
        "NOTICE\n------\nThe office is closed on 15 August and on 2 October 2025.\nBills due on these days may be paid"
        " a day later.\nBring bill 4, 5 or 6 with you.\n------\n",
        "",
    ],
)
def test_other_text_is_none(text: str) -> None:
    assert not looks_printed(text, ".txt", 0)


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("separator", [",", ";", "\t"])
def test_a_line_break_in_a_value_makes_no_report_of_a_table(quote: str, separator: str) -> None:
    """Found by ``test_csv_dialects``: most of its lines are pieces of records."""
    rows = [["A", "B", "C", "D", "E"], *[["0", "", "", "", ""]] * 4, *[["0", "", "", "\n", ""]] * 4]
    text = "\r\n".join(separator.join(f"{quote}{cell}{quote}" for cell in row) for row in rows)
    assert not looks_printed(text, ".csv", 0)


def test_columns_one_space_apart_between_rules_are_a_report() -> None:
    lines = [f"{n:>6}.25 {n:02d}/04/2025 HOTEL {n * 37}" for n in range(1, 9)]
    text = NL.join(["-" * 34, "     Rate Date       Party Name", "-" * 34, *lines, "-" * 34])
    (table,) = read(text, told=True)
    assert table["columns"] == ["Rate", "Date", "Party Name"]
    assert rows(table)[0] == ["1.25", "01/04/2025", "HOTEL 37"]


def test_bytes_with_a_printers_code_among_them_are_no_report() -> None:
    assert sniff(BytesSource(b"\x1b@" + bytes(range(256)) * 8), ".prn").format == "binary"


# ----------------------------------------------------------------------------------------------------------- its tables
def test_a_plain_report() -> None:
    table, _ = read(REPORT, told=True)
    assert (table["name"], table["columns"]) == ("data", ["Bill No", "Party", "Amount"])
    assert rows(table)[0] == ["S-0001", "HOTEL DECCAN", "1,250.00"]
    assert table["rows"][0][LOCATOR] == "page=1,line=5"
    assert table["locator"]["header_line"] == 3


def test_a_customer_named_total_is_a_customer() -> None:
    text = REPORT.replace("CAFE GOODLUCK", "TOTAL FITNESS") + f"{'Total':<28}{'1,820.50':>12}\n"
    tables = read(text)
    assert [row[1] for row in rows(tables[0])] == ["HOTEL DECCAN", "TOTAL FITNESS", "SAI KRUPA STORES"]
    assert [why for why, _ in aside(tables)] == ["preamble", "total"]


def test_a_total_that_says_nothing_is_known_by_its_sum() -> None:
    lines = REPORT.splitlines()
    tables = read(
        NL.join([*lines[:7], f"{'':<28}{'1,820.50':>12}", "S-0004    ROYAL                    10.00"])
    )
    assert len(rows(tables[0])) == 4
    assert aside(tables)[-1] == ("total", "1,820.50")
    tables = read(
        NL.join([*lines[:7], f"{'':<28}{'1,820.40':>12}", "S-0004    ROYAL                    10.00"])
    )
    assert ("total", "1,820.40") not in aside(tables)  # it is not their sum, and is kept with its reason
    assert ("note", "1,820.40") in aside(tables)


def test_headings_above_rows_are_their_section() -> None:
    text = REPORT.replace("S-0001", "PUNE\nS-0001").replace("S-0003", "\nNASHIK BRANCH\nS-0003")
    table = read(text)[0]
    assert table["columns"][-1] == "section"
    assert [row[-1] for row in rows(table)] == ["PUNE", "PUNE", "NASHIK BRANCH"]


def test_a_second_line_of_a_name_joins_its_row() -> None:
    text = REPORT.replace("480.50", "480.50\n          (KOTHRUD BRANCH)")
    assert rows(read(text)[0])[1] == ["S-0002", "CAFE GOODLUCK (KOTHRUD BRANCH)", "480.50"]


def test_names_longer_than_their_column() -> None:
    long = "S-0004    SHRI SAI KRUPA PROVISION      99.00"
    glued = "S-0005    SHRI SAI KRUPA PROVISION AND ST99.00"
    tables = read(REPORT.rsplit("-" * 40, 1)[0] + long + NL + glued)
    assert rows(tables[0])[-1] == ["S-0004", "SHRI SAI KRUPA PROVISION", "99.00"]
    assert aside(tables)[-1] == ("misaligned", glued)


def test_another_header_begins_another_table() -> None:
    more = """
TAX SUMMARY
--------------------------------
Rate        Taxable          Tax
--------------------------------
5%           100.00         5.00
12%          250.00        30.00
--------------------------------
"""
    first, second, _ = read(REPORT + more)
    assert (first["name"], second["name"]) == ("data", "data 2")
    assert rows(second) == [
        ["5%", "100.00", "5.00", "TAX SUMMARY"],
        ["12%", "250.00", "30.00", "TAX SUMMARY"],
    ]


def test_a_month_across_the_head_of_each_column() -> None:
    text = """
---------------------------------------
Party            Apr-25  May-25   Total
---------------------------------------
HOTEL DECCAN     100.00  200.00  300.00
CAFE GOODLUCK     10.00           10.00
---------------------------------------
"""
    (table,) = read(text)
    assert table["columns"] == ["Party", "Apr-25", "May-25", "Total"]
    assert rows(table)[1] == ["CAFE GOODLUCK", "10.00", None, "10.00"]


def test_a_report_without_a_header_has_numbered_columns() -> None:
    table = read(
        NL.join(f"{n:<6}{'ITEM ' + 'ABCDEFGHJK'[n % 10]:<20}{n * 1.25:>10.2f}" for n in range(1, 13))
    )[0]
    assert table["columns"] == ["column_1", "column_2", "column_3"]
    assert table["warnings"][0] == "no header found; columns are numbered"
    assert len(table["rows"]) == 12


def test_a_bill_with_its_items_under_it_says_what_it_is() -> None:
    head = [
        "Bill No   Date        Party                Amount",
        "          Item          Qty     Rate     Value",
    ]
    out = ["-" * 50, *head, "-" * 50]
    for n in range(1, 5):
        out.append(f"B-{n:04d}    0{n}/04/2025  {'HOTEL DECCAN':<18}{n * 300.0:>9.2f}")
        out += [f"          {item:<12}{n:>5}{100.0:>9.2f}{n * 100.0:>10.2f}" for item in ("RICE", "OIL")]
    table = read(NL.join(out))[0]
    assert len(table["rows"]) == 12
    assert any("printed over several lines" in warning for warning in table["warnings"])


def test_nothing_is_dropped_silently() -> None:
    """Every line of the corpus that says anything is in a row, in a heading of one, or set aside with its reason."""
    for path in inputs():
        data = path.read_bytes()
        sniffed = sniff(BytesSource(data), extension_of(path.name))
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "input"
            shutil.copyfile(path, local)
            tables = snapshot(PrintedParser().parse(ParseSource(local, sniffed)))
        encoding = tables[0]["locator"]["encoding"]
        lines = re.split(r"\r\n|\n|\f", without_codes(data)[0].decode(encoding))
        header = {word for t in tables for name in t["original_columns"] if name for word in name.split()}
        said = {
            w for t in tables for row in t["rows"] for value in row.values() if value for w in value.split()
        }
        for line in lines:
            if line.startswith("@PJL") or is_rule(line):
                continue
            words = {word for _, _, text in spans(line) for word in text.split() if word.strip("<>-=:")}
            assert words <= said | header, (path.name, line)


# ------------------------------------------------------------------------------------------------- what cannot be read
@pytest.mark.parametrize("text", ["\f\f", "-----\n-----\n", "NOTICE\n------\nThe office is closed today.\n"])
def test_a_report_without_rows_says_so(text: str) -> None:
    with pytest.raises(ParseError) as err:
        read(text)
    assert err.value.reason == NO_TABLES_FOUND


def test_limits() -> None:
    with pytest.raises(ParseError) as err:
        read(REPORT, parser=PrintedParser(max_columns=2))
    assert err.value.reason == TOO_MANY_COLUMNS
    with pytest.raises(ParseError) as err:
        read("x" * (2 * MAX_LINE))
    assert err.value.reason == CORRUPT_FILE


# --------------------------------------------------------------------------------------------- golden corpus
def inputs() -> list[Path]:
    return sorted(p for p in CORPUS.iterdir() if p.suffix != ".json")


@pytest.mark.parametrize("path", inputs(), ids=lambda p: p.name)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each report; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites the snapshots
    (review the diff: it is the parser's behaviour)."""
    sniffed = sniff(BytesSource(path.read_bytes()), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "printed"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------------------- round trip
_WORDS = [
    "HOTEL",
    "DECCAN",
    "CAFE",
    "GOODLUCK",
    "SAI",
    "KRUPA",
    "STORES",
    "ROYAL",
    "AGENCY",
    "AND",
    "SONS",
    "LTD",
    "A",
]


def _name(r: random.Random, width: int) -> str:
    return " ".join(r.choice(_WORDS) for _ in range(r.randint(1, 5)))[:width].strip()


_COLUMNS: dict[str, tuple[str, int, Callable[[random.Random], str]]] = {
    "Bill No": ("<", 8, lambda r: f"S-{r.randint(1, 9999):04d}"),
    "Date": ("<", 10, lambda r: f"{r.randint(1, 28):02d}/{r.randint(1, 12):02d}/2025"),
    "Party Name": ("<", 26, lambda r: _name(r, 26)),
    "City": ("<", 12, lambda r: r.choice(["PUNE", "MUMBAI", "NASHIK", ""])),
    "Item": ("<", 18, lambda r: _name(r, 18)),
    "Qty": (">", 6, lambda r: str(r.randint(1, 900))),
    "Disc %": (">", 7, lambda r: r.choice(["", f"{r.random() * 20:.2f}"])),
    "Amount": (">", 13, lambda r: f"{r.random() * 10 ** r.randint(2, 6):,.2f}"),
}


def print_report(seed: int) -> tuple[bytes, list[str], list[list[str | None]]]:
    """A table as such software prints it: pages with their head, one way to draw the header, blank where a value is
    missing, headings above groups. Every row has a bill and an amount, as a business's reports do."""
    r = random.Random(seed)
    others = [name for name in _COLUMNS if name not in ("Bill No", "Amount")]
    names = ["Bill No", "Amount", *r.sample(others, r.randint(1, len(others)))]
    r.shuffle(names)
    style, gap, grouped = (
        r.choice(["ruled", "under", "pieces", "bars"]),
        " " * r.randint(1, 3),
        r.random() < 0.3,
    )

    def line(values: list[str]) -> str:
        cells = [f"{v:{_COLUMNS[name][0]}{_COLUMNS[name][1]}}" for name, v in zip(names, values, strict=True)]
        return f"| {' | '.join(cells)} |" if style == "bars" else gap.join(cells).rstrip()

    dashes = ["-" * _COLUMNS[name][1] for name in names]
    head, rule, box = line(names), "-" * len(gap.join(dashes)), f"+-{'-+-'.join(dashes)}-+"
    top = {"ruled": [rule, head, rule], "under": ["", head, rule], "bars": [box, head, box]}
    top["pieces"] = ["", head, gap.join(dashes)]
    out: list[str] = []
    wanted: list[list[str | None]] = []
    section = None
    for page in range(1, r.randint(1, 4) + 1):
        out += [f"{chr(12) if page > 1 else ''}SHREE GANESH TRADERS   Page : {page}", *top[style]]
        for n in range(r.randint(6, 30)):
            if grouped and n % 7 == 0:
                section = f"GROUP {r.choice('ABCDEF')}"
                out.append(section)
            values = [_COLUMNS[name][2](r) for name in names]
            wanted.append([*[value or None for value in values], *([section] if grouped else [])])
            out.append(line(values))
        out += [box if style == "bars" else rule, f"Page Total : {r.randint(100, 9_999_999) / 100:,.2f}"]
    return "\r\n".join(out).encode(), names, wanted


@pytest.mark.parametrize(
    "seeds", [range(n, n + 50) for n in range(0, 300, 50)], ids=lambda s: f"{s[0]}-{s[-1]}"
)
def test_a_report_reads_back_as_the_rows_it_was_printed_from(seeds: range) -> None:
    for seed in seeds:
        data, names, wanted = print_report(seed)
        table, _ = read(data)
        assert table["columns"][: len(names)] == names, seed
        assert rows(table) == wanted, seed
