"""The workbook-stream walk calamine gets to skip (P1-T14): sheets announcing or spanning more than .xls allows."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from parse_worker.formats.biff import ANNOUNCED_TOO_MANY, SPANS_TOO_MANY, oversized_sheet
from parse_worker.formats.cfb import workbook_stream
from parse_worker.testing import Sheet, make_xls

CORPUS = Path(__file__).parent / "corpus"
BOF, EOF, CONTINUE = 0x0809, 0x000A, 0x003C
NUMBER, LABEL_SST, MUL_RK, FORMULA, STRING, DIMENSIONS = 0x0203, 0x00FD, 0x00BD, 0x0006, 0x0207, 0x0200


def record(kind: int, data: bytes = b"") -> bytes:
    return struct.pack("<HH", kind, len(data)) + data


def bof() -> bytes:
    return record(BOF, struct.pack("<HH", 0x0600, 0x0010) + bytes(12))


def dimensions(first_row: int, last_row: int, first_col: int, last_col: int) -> bytes:
    return record(DIMENSIONS, struct.pack("<IIHHH", first_row, last_row, first_col, last_col, 0))


def number(row: int, col: int) -> bytes:
    return record(NUMBER, struct.pack("<HHHd", row, col, 0, 1.5))


def workbook(*sheet: bytes) -> bytes:
    """A workbook stream: the globals with one BoundSheet8, then the sheet's records."""

    def globals_(offset: int) -> bytes:
        bound = record(0x0085, struct.pack("<IBB", offset, 0, 0) + b"\x01\x00S")
        return bof() + bound + record(EOF)

    head = globals_(0)
    return globals_(len(head)) + bof() + b"".join(sheet) + record(EOF)


@pytest.mark.parametrize(
    "data",
    [
        make_xls([Sheet("Members", [["Members"], ["id", "name"], [1, "Asha"]], merges=[(0, 0, 0, 1)])]),
        make_xls([Sheet("Ledger", [["id", "amount"], *([i, i * 1.5] for i in range(400))])]),
        (CORPUS / "spreadsheet" / "legacy.xls").read_bytes(),
    ],
    ids=["small", "big", "legacy"],
)
def test_real_workbooks_pass(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "book.xls"
    path.write_bytes(data)
    stream = workbook_stream(path)
    assert stream is not None and stream[:2] == struct.pack("<H", BOF)
    assert oversized_sheet(stream) is None


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ([dimensions(0, 65_536, 0, 256)], None),  # the largest .xls sheet
        ([dimensions(0, 65_537, 0, 256)], ANNOUNCED_TOO_MANY),
        ([dimensions(0, 65_536, 0, 257)], ANNOUNCED_TOO_MANY),
        # Found by the damaged-file fuzzer (P1-T14): the last row before the first; calamine's u32 subtraction
        # wraps round and it reserved some 9 trillion cells
        ([dimensions(0x00720065, 0x000A0073, 0, 0x0809)], ANNOUNCED_TOO_MANY),
        ([dimensions(5, 0, 0, 0)], None),  # an empty sheet's record: calamine reserves one cell
        ([number(0, 0), number(65_535, 255)], None),
        ([number(0, 0), number(65_535, 256)], SPANS_TOO_MANY),
        (
            [
                number(65_535, 0),
                record(MUL_RK, struct.pack("<HH", 0, 0) + bytes(6 * 300) + struct.pack("<H", 299)),
            ],
            SPANS_TOO_MANY,
        ),
        ([record(FORMULA, struct.pack("<HH", 65_535, 0) + bytes(16)), number(0, 300)], SPANS_TOO_MANY),
        # an embedded chart's records are skipped, as calamine skips them
        ([bof(), number(0, 0), number(65_535, 400), record(EOF), number(1, 1)], None),
    ],
    ids=[
        "largest",
        "row-past",
        "column-past",
        "wrapped",
        "empty",
        "span-largest",
        "span-past",
        "mul-rk",
        "formula",
        "chart",
    ],
)
def test_sheets_larger_than_xls_allows(records: list[bytes], expected: str | None) -> None:
    assert oversized_sheet(workbook(*records)) == expected


@pytest.mark.parametrize(
    "stream",
    [
        # calamine stops with an error of its own before it allocates anything
        workbook(record(DIMENSIONS, bytes(7))),  # a DIMENSIONS record of no known length
        workbook(number(0, 0), b"\x03\x02\xff\x00"),  # a record longer than the stream
        workbook(record(FORMULA, bytes(8))),  # a formula too short to read
        # the workbook is encrypted
        record(BOF) + record(0x002F, b"\x01\x00") + workbook(dimensions(0, 0xFFFFFF, 0, 0xFFFF)),
    ],
    ids=["dimensions-length", "truncated", "short-formula", "encrypted"],
)
def test_no_verdict_where_calamine_stops_on_its_own(stream: bytes) -> None:
    assert oversized_sheet(stream) is None


def test_continue_records_belong_to_the_record_before_them() -> None:
    # A CONTINUE record holding a DIMENSIONS record's bytes is data, not a record of its own.
    hidden = dimensions(0, 0xFFFFFF, 0, 0xFFFF)
    assert oversized_sheet(workbook(number(0, 0), record(CONTINUE, hidden))) is None
    assert oversized_sheet(workbook(number(0, 0), hidden)) == ANNOUNCED_TOO_MANY
