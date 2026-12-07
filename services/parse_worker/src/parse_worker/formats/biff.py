"""The records of an .xls workbook stream (BIFF), walked before calamine reads them (P1-T14).

calamine 0.38 (python-calamine 0.10, ``xls.rs``) reads every worksheet while it opens the workbook. It reserves room
for the cells a sheet's DIMENSIONS record announces (rows times columns, a subtraction that wraps round on 32 bits
when the last row is before the first) and then lays the cells (and, apart, the formulas) out in one block spanning
every row and column they use. A damaged record can ask for terabytes, and the process aborts. No .xls sheet has more
than 65,536 rows of 256 columns (BIFF8; older versions fewer), so a sheet announcing or spanning more is damaged:
``CORRUPT_FILE`` before calamine sees it. Records are walked as calamine walks them: the workbook globals up to their
EOF for each sheet's offset (BoundSheet8), then each sheet from there to its own EOF, embedded substreams (charts)
skipped; where calamine would stop with an error of its own there is no verdict.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator

MAX_CELLS = 65_536 * 256
ANNOUNCED_TOO_MANY = "a worksheet's dimensions are larger than an .xls sheet can be"
SPANS_TOO_MANY = "a worksheet's cells span more rows and columns than an .xls sheet has"

BOF, EOF, CONTINUE, FILE_PASS, BOUND_SHEET = 0x0809, 0x000A, 0x003C, 0x002F, 0x0085
DIMENSIONS, FORMULA, STRING, MUL_RK = 0x0200, 0x0006, 0x0207, 0x00BD
# Number, Label, RString, BoolErr, RK, LabelSst: a cell's row and column come first
CELLS = frozenset({0x0203, 0x0204, 0x00D6, 0x0205, 0x027E, 0x00FD})
_U32 = 0xFFFFFFFF


class _StreamError(Exception):
    """calamine would stop here with an error of its own."""


def oversized_sheet(stream: bytes) -> str | None:
    """Why a worksheet in this workbook stream is larger than an .xls sheet can be; ``None`` when none is, or when
    calamine would stop on the stream with an error before it allocated."""
    try:
        for offset in _sheet_offsets(stream):
            if offset > len(stream):
                return None  # calamine panics on it
            problem = _sheet(stream, offset)
            if problem is not None:
                return problem
    except _StreamError:
        return None
    return None


def _sheet_offsets(stream: bytes) -> list[int]:
    offsets = []
    for kind, data in _records(stream, 0):
        if kind == FILE_PASS and len(data) >= 2 and _u16(data, 0) != 0:
            raise _StreamError  # encrypted: calamine stops
        if kind == BOUND_SHEET:
            if len(data) < 4:
                raise _StreamError
            offsets.append(struct.unpack_from("<I", data)[0])
        elif kind == EOF:
            break
    return offsets


def _sheet(stream: bytes, offset: int) -> str | None:
    span = _Span()
    formula_at = (0, 0)
    seen_bof, depth = False, 0
    for kind, data in _records(stream, offset):
        if depth:
            depth += 1 if kind == BOF else -1 if kind == EOF else 0
            continue
        if kind == BOF:
            depth += 1 if seen_bof else 0
            seen_bof = True
        elif kind == DIMENSIONS:
            if _announced(data) > MAX_CELLS:
                return ANNOUNCED_TOO_MANY  # calamine reserves it on the spot
        elif kind in CELLS and len(data) >= 4:
            span.add(_u16(data, 0), _u16(data, 2))
        elif kind == MUL_RK:
            if len(data) < 6:
                raise _StreamError
            first = _u16(data, 2)
            count = (_u16(data, len(data) - 2) - first + 1) & 0xFFFF  # calamine's u16 arithmetic
            if len(data) != 6 + 6 * count:
                raise _StreamError
            if count:
                span.add(_u16(data, 0), first)
                span.add(_u16(data, 0), first + count - 1)
        elif kind == FORMULA:
            if len(data) < 20:
                raise _StreamError
            formula_at = (_u16(data, 0), _u16(data, 2))
            span.add(*formula_at)
        elif kind == STRING:  # a formula's text value, at the last formula's cell
            span.add(*formula_at)
        elif kind == EOF:
            break
    return SPANS_TOO_MANY if span.cells() > MAX_CELLS else None


class _Span:
    """The rows and columns a sheet's cells use, as calamine's ``Range::from_sparse`` lays them out."""

    def __init__(self) -> None:
        self.rows: tuple[int, int] | None = None
        self.cols = (0, 0)

    def add(self, row: int, col: int) -> None:
        if self.rows is None:
            self.rows, self.cols = (row, row), (col, col)
        else:
            self.rows = (min(self.rows[0], row), max(self.rows[1], row))
            self.cols = (min(self.cols[0], col), max(self.cols[1], col))

    def cells(self) -> int:
        if self.rows is None:
            return 0
        return (self.rows[1] - self.rows[0] + 1) * (self.cols[1] - self.cols[0] + 1)


def _announced(data: memoryview) -> int:
    """The cells calamine reserves for a DIMENSIONS record (``parse_dimensions``)."""
    if len(data) == 10:
        first_row, last_row, first_col, last_col = struct.unpack_from("<4H", data)
    elif len(data) in (14, 16):
        first_row, last_row = struct.unpack_from("<2I", data)
        first_col, last_col = struct.unpack_from("<2H", data, 8)
    else:
        raise _StreamError
    if first_col > 0xFF or last_col < first_col:
        first_col = 0
    if last_row >= 1 and last_col >= 1:
        end_row, end_col = last_row - 1, last_col - 1
    else:
        end_row, end_col = first_row, first_col
    return int((end_row - first_row + 1) & _U32) * int((end_col - first_col + 1) & _U32)


def _records(stream: bytes, at: int) -> Iterator[tuple[int, memoryview]]:
    """Records from ``at`` as calamine's ``RecordIter`` reads them; the CONTINUE records after one are part of it."""
    view, end = memoryview(stream), len(stream)
    while at < end:
        if end - at < 4:
            raise _StreamError
        kind, length = struct.unpack_from("<HH", stream, at)
        if end - at < length + 4:
            raise _StreamError
        data = view[at + 4 : at + 4 + length]
        at += 4 + length
        while end - at > 4 and _u16(stream, at) == CONTINUE:
            length = _u16(stream, at + 2)
            if end - at < length + 4:
                raise _StreamError
            at += 4 + length
        yield kind, data


def _u16(data: bytes | memoryview, at: int) -> int:
    return int(struct.unpack_from("<H", data, at)[0])
