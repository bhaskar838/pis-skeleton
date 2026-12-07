"""Spreadsheets (P1-T4b, SPEC §5.7): .xlsx .xlsm .xlsb .xls .ods → N tables per sheet, the cells around them, formulas.

python-calamine (Rust) reads every format and gives each cell's value (a formula's cached result). For OOXML
workbooks ``formats.ooxml`` adds what calamine leaves out: formula text and error values (``#DIV/0!``).

Every worksheet, in workbook order (hidden ones too, flagged), is read in two streaming passes:

1. **Occupancy.** Which cells hold a value (whitespace is not one); a merged range counts as filled when its first
   cell is.
2. **Islands.** Blank rows and blank columns separate tables: the used area is cut again and again (XY-cut) until
   no blank row or column crosses a block. A block of one row (or one cell) is not a table: its cells go to the
   ``cells outside tables`` dataset (titles, notes, a lone total), with the sheet and cell they came from.
3. **Layout of each table** (``formats.layout``, as for delimited text but on typed values): leading rows with fewer
   than half their cells filled, or with one value only (a title merged across the table), are a preamble (moved to
   cells outside tables); the next row is the header when it reads differently from the values below it; up to
   three header rows when the one above groups it (a merged range, or "Q1" written once above "Jan Feb Mar"),
   flattened as ``Parent / Child``.
4. **Values**, as received (plan D8): whole numbers without ``.0``, other numbers in shortest form, dates and times
   ISO 8601, durations ISO 8601 (``PT36H``), booleans ``true``/``false``, errors as Excel shows them. Every cell a
   merged range covers repeats the range's value, which is what the sheet shows; a warning counts the ranges.

Datasets: one per table, named after its sheet (``Sales``, ``Sales (2)``, …) with locator ``{"sheet", "range",
"header_rows"}`` and rows ``sheet=Sales!A5:F5``; then ``cells outside tables`` (sheet, cell, value, reason) and
``formulas`` (sheet, cell, formula), when there are any. Formula text exists for OOXML workbooks only: calamine does
not expose it for .xls, .xlsb and .ods (ADR-0020).

calamine allocates from an .xls file's own numbers before checking them: it follows a sector chain that loops until
memory runs out, and reserves the cells a damaged sheet record announces (terabytes). ``formats.cfb`` and
``formats.biff`` walk the file first, and such a file is ``CORRUPT_FILE``.
"""

from __future__ import annotations

import datetime as dt
import json
import tempfile
from array import array
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from openpyxl.utils.cell import get_column_letter
from python_calamine import (
    CalamineError,
    CalamineSheet,
    CalamineWorkbook,
    PasswordError,
    SheetTypeEnum,
    SheetVisibleEnum,
)

from parse_worker.contracts import CORRUPT_FILE, ENCRYPTED_FILE, SHEET_TOO_LARGE, SniffResult
from parse_worker.formats import biff, cfb, ooxml
from parse_worker.formats.base import (
    BATCH_ROWS,
    EXACT_INT,
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    as_text,
    duration_text,
    record_batches,
    row_locator,
    rust_panic,
)
from parse_worker.formats.layout import (
    HEADER_KINDS,
    PREAMBLE_ROWS,
    VALUE_KINDS,
    cell_kind,
    header_votes,
    is_header,
    needed_filled,
)
from parse_worker.sniff import MACROS

LOOSE = "cells outside tables"
LOOSE_HEADERS = ("sheet", "cell", "value", "reason")
FORMULAS = "formulas"
FORMULA_HEADERS = ("sheet", "cell", "formula")
PREAMBLE, OUTSIDE = "preamble", "outside_table"

SAMPLE_ROWS = 200  # rows of each table its layout is decided on
MAX_HEADER_ROWS = 3
# Cells one sheet may span (rows from the top x used columns). calamine holds a sheet densely (~35 bytes a cell
# plus its text), so 20 million fits the sandbox's 1.5 GB job limit; bigger sheets end there or here.
MAX_CELLS = 20_000_000
CELLS_PER_BATCH = 2_000_000

Value = Any  # what calamine returns: str | float | int | bool | date | datetime | time | timedelta
Row = tuple[Sequence[str | None], str]
LooseSink = Callable[[str, int, int, str, str], None]  # sheet, row, column (0-based), text, reason


# ----------------------------------------------------------------------------------------------------- values
def is_blank(value: Value) -> bool:
    """An empty cell (calamine gives ``""``) or one holding only whitespace."""
    return value is None or (isinstance(value, str) and not value.strip())


def cell_text(value: Value) -> str | None:
    """The Bronze text of a cell value; an empty cell is null (whitespace is kept: it was received).

    Called for every cell: the common classes are tested first, by identity."""
    cls = value.__class__
    if cls is str:
        return value or None
    if cls is float:
        if value.is_integer() and -EXACT_INT < value < EXACT_INT:
            return str(int(value))
        return as_text(value)
    if value is None:
        return None
    if cls is dt.timedelta:
        return duration_text(value)
    return as_text(value)


def value_kind(value: Value) -> str:
    """The :mod:`formats.layout` kind of a typed cell value."""
    if isinstance(value, str):
        return cell_kind(value)
    if value is None:
        return "empty"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "year" if float(value).is_integer() and 1900 <= value <= 2099 else "number"
    return "date"  # date, datetime, time, timedelta


def visibility(state: SheetVisibleEnum) -> str | None:
    """None for a visible sheet; ``hidden`` (unhide in the menu) or ``very_hidden`` (only code can unhide it)."""
    if state == SheetVisibleEnum.Hidden:
        return "hidden"
    if state == SheetVisibleEnum.VeryHidden:
        return "very_hidden"
    return None


def cell_ref(row: int, column: int) -> str:
    """``F5`` for 0-based (4, 5)."""
    return f"{get_column_letter(column + 1)}{row + 1}"


# ---------------------------------------------------------------------------------------------------- islands
def _runs(numbers: Iterable[int]) -> list[tuple[int, int]]:
    """Consecutive runs of increasing integers: 1 2 3 7 8 → (1, 3) (7, 8)."""
    runs: list[tuple[int, int]] = []
    for n in numbers:
        if runs and runs[-1][1] == n - 1:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


def islands(masks: Sequence[int]) -> list[tuple[int, int, int, int]]:
    """Blocks ``(r0, r1, c0, c1)`` (inclusive) of filled cells that no blank row or blank column crosses.

    ``masks[r]`` has bit ``c`` set when cell (r, c) is filled. Each block is cut by its blank rows, the pieces by
    their blank columns, and so on until nothing changes (recursive XY-cut, with a stack: no recursion limit)."""
    width = max((m.bit_length() for m in masks), default=0)
    if not width:
        return []
    found: list[tuple[int, int, int, int]] = []
    stack = [(0, len(masks) - 1, 0, width - 1)]
    while stack:
        r0, r1, c0, c1 = stack.pop()
        span = ((1 << (c1 - c0 + 1)) - 1) << c0
        rows = _runs(r for r in range(r0, r1 + 1) if masks[r] & span)
        if rows != [(r0, r1)]:
            stack.extend((a, b, c0, c1) for a, b in rows)
            continue
        union = 0
        for r in range(r0, r1 + 1):
            union |= masks[r]
        columns = _runs(c for c in range(c0, c1 + 1) if union >> c & 1)
        if columns != [(c0, c1)]:
            stack.extend((r0, r1, a, b) for a, b in columns)
            continue
        found.append((r0, r1, c0, c1))
    return sorted(found, key=lambda b: (b[0], b[2]))  # reading order: top to bottom, then left to right


# ----------------------------------------------------------------------------------------------------- layout
@dataclass(frozen=True)
class SampleRow:
    """One of a block's first rows: Bronze texts (merged ranges filled), kinds, and which cells hold their own value
    (bit ``j``: not a cell a merged range repeats into)."""

    texts: list[str | None]
    kinds: list[str]
    own: int

    @property
    def values(self) -> int:
        """Distinct values in the row: a merged range counts once."""
        return self.own.bit_count()


@dataclass
class Block:
    """One island: rows ``r0..r1`` of the sheet's row list, columns ``c0..c1`` of its rows (relative)."""

    r0: int
    r1: int
    c0: int
    c1: int
    sample: list[SampleRow] = field(default_factory=list)
    offsets: array[int] = field(default_factory=lambda: array("q"))  # where each row's texts are in the spill
    own: dict[int, int] = field(default_factory=dict)  # SampleRow.own of the rows a merged range covers

    @property
    def height(self) -> int:
        return self.r1 - self.r0 + 1

    @property
    def width(self) -> int:
        return self.c1 - self.c0 + 1


@dataclass(frozen=True)
class Merge:
    """A merged range in row-list / relative-column coordinates (inclusive)."""

    r0: int
    c0: int
    r1: int
    c1: int


@dataclass(frozen=True)
class TableLayout:
    start: int  # first row of the table within the block (rows above it are a preamble)
    header_rows: int


def _filled(kinds: Sequence[str]) -> int:
    return sum(1 for k in kinds if k != "empty")


def _preamble(row: SampleRow, width: int) -> bool:
    """A title, a note, a date line: too few cells filled, or one value only (a title merged across the table)."""
    return _filled(row.kinds) < needed_filled(width) or (width >= 2 and row.values < 2)


def grouping(block: Block, merges: Sequence[Merge], upper: int) -> str | None:
    """How header row ``upper`` (block-relative) groups the row below it: ``"merge"`` (a merged range in it spans
    columns, or reaches down into the next row), ``"blank"`` (a label written once: blank cells after a filled one,
    above filled cells), or None."""
    row = block.r0 + upper
    for m in merges:
        inside = block.c0 <= m.c0 and m.c1 <= block.c1
        if inside and ((m.r0 == row and m.c1 > m.c0) or m.r0 <= row < m.r1):
            return "merge"
    above, below = block.sample[upper].texts, block.sample[upper + 1].texts
    seen = False
    for a, b in zip(above, below, strict=True):
        if a is not None:
            seen = True
        elif seen and b is not None:
            return "blank"
    return None


def table_layout(block: Block, merges: Sequence[Merge]) -> TableLayout | None:
    """Where the table starts and how many header rows it has; None if the block is not a table."""
    rows = block.sample
    start = next((i for i, row in enumerate(rows[:PREAMBLE_ROWS]) if not _preamble(row, block.width)), None)
    if start is None or block.height - start < 2:
        return None
    if not is_header(rows[start].kinds, [r.kinds for r in rows[start + 1 :]]):
        return TableLayout(start, 0)
    count = 1
    while count < MAX_HEADER_ROWS and start + count + 1 < len(rows):
        kinds = rows[start + count].kinds
        if not _filled(kinds) or any(k not in HEADER_KINDS for k in kinds):
            break
        evidence = grouping(block, merges, start + count - 1)
        votes = header_votes(kinds, [r.kinds for r in rows[start + count + 1 :]])
        # A label written once is weak evidence: the row must also read differently from the rows below it. A
        # merged range is strong: a row of text under it is a header unless the rows below say otherwise.
        merged_ok = evidence == "merge" and votes == 0 and not any(k in VALUE_KINDS for k in kinds)
        if evidence is None or not (votes > 0 or merged_ok):
            break
        count += 1
    if start and count < MAX_HEADER_ROWS and group_above(block, merges, start):
        return TableLayout(start - 1, count + 1)
    return TableLayout(start, count)


def group_above(block: Block, merges: Sequence[Merge], start: int) -> bool:
    """Whether the sparse row above header row ``start`` holds group labels written once ("Q1" above "Jan Feb Mar",
    "Q2" above "Apr May Jun") rather than a title: two labels or more, the first column blank (titles start there),
    every label above a named column, and the header clearly above values."""
    above, header = block.sample[start - 1], block.sample[start]
    return (
        above.texts[0] is None
        and above.values >= 2
        and all(k in HEADER_KINDS for k in above.kinds)
        and all(h is not None for a, h in zip(above.texts, header.texts, strict=True) if a is not None)
        and grouping(block, merges, start - 1) is not None
        and header_votes(header.kinds, [r.kinds for r in block.sample[start + 1 :]]) > 0
    )


def header_names(rows: Sequence[Sequence[str | None]]) -> list[str | None]:
    """Header rows → one name per column, ``Parent / Child``. A blank in an upper row takes the name on its left
    when both columns have names below (a group written once, without merging); repeats collapse (a name merged
    down over two rows is one name)."""
    grid = [list(r) for r in rows]
    width = len(grid[0])

    def named_below(k: int, j: int) -> bool:
        return any(grid[m][j] is not None for m in range(k + 1, len(grid)))

    for k in range(len(grid) - 1):
        for j in range(1, width):
            if (
                grid[k][j] is None
                and grid[k][j - 1] is not None
                and named_below(k, j)
                and named_below(k, j - 1)
            ):
                grid[k][j] = grid[k][j - 1]
    names: list[str | None] = []
    for j in range(width):
        parts: list[str] = []
        for row in grid:
            value = row[j]
            if value is not None and value.strip() and (not parts or parts[-1] != value):
                parts.append(value)
        names.append(" / ".join(parts) if parts else None)
    return names


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


# ----------------------------------------------------------------------------------------------------- parser
@dataclass
class _Sheet:
    """One worksheet read into blocks; the rows of every block are in the spill file."""

    name: str
    visibility: str | None
    row_offset: int  # sheet row of the first row calamine yields
    col_offset: int  # sheet column of the first column of each row
    blocks: list[Block]
    merges: list[Merge]


@contextmanager
def _calamine(what: str) -> Iterator[None]:
    """Calamine's errors as quarantine reasons. On some damaged files its Rust code panics instead (a truncated
    ``.xls``: ``slice index starts at 1536 but ends at 1484``): corrupt too, not a parser bug of ours."""
    try:
        yield
    except PasswordError:
        raise ParseError(ENCRYPTED_FILE, "the workbook is password protected") from None
    except CalamineError as exc:
        raise ParseError(CORRUPT_FILE, f"unreadable {what} ({type(exc).__name__})") from None
    except BaseException as exc:
        if not rust_panic(exc):
            raise
        raise ParseError(CORRUPT_FILE, f"unreadable {what} (the reader stopped on damaged data)") from None


def _open(source: ParseSource) -> CalamineWorkbook:
    if source.sniff.format == "xls":
        _check_xls(source.path)
    with _calamine("workbook"):
        return CalamineWorkbook.from_path(str(source.path))


def _check_xls(path: Path) -> None:
    """calamine allocates from an .xls file's own numbers before it checks them: a sector chain that loops
    (``formats.cfb``), a sheet that announces or spans more cells than .xls allows (``formats.biff``)."""
    if cfb.chain_loops(path):
        raise ParseError(CORRUPT_FILE, "a sector chain of the workbook file loops back on itself")
    stream = cfb.workbook_stream(path)
    if stream is not None and (problem := biff.oversized_sheet(stream)) is not None:
        raise ParseError(CORRUPT_FILE, problem)


def _worksheet(book: CalamineWorkbook, name: str) -> CalamineSheet:
    with _calamine("worksheet"):
        return book.get_sheet_by_name(name)


def _spilled(fh: IO[str], row: Callable[[list[str]], Row]) -> Iterator[Row]:
    for line in fh:
        yield row(json.loads(line))


def _loose_row(item: list[str]) -> Row:
    sheet, cell, _, _ = item
    return item, row_locator(sheet=f"{sheet}!{cell}")


def _formula_row(item: list[str]) -> Row:
    sheet, cell, _ = item
    return item, row_locator(sheet=f"{sheet}!{cell}")


@dataclass
class SpreadsheetParser:
    name: str = "spreadsheet"
    version: str = "1"
    formats: frozenset[str] = frozenset({"xlsx", "xlsb", "xls", "ods"})
    max_cells: int = MAX_CELLS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        scratch = source.path.parent  # the sandbox's /tmp is a small tmpfs; the input's directory is not
        with (
            tempfile.TemporaryFile("w+b", dir=scratch) as spill,
            tempfile.TemporaryFile("w+", encoding="utf-8", newline="\n", dir=scratch) as loose,
            tempfile.TemporaryFile("w+", encoding="utf-8", newline="\n", dir=scratch) as formulas,
        ):
            counts = {LOOSE: 0, FORMULAS: 0}

            def add_loose(sheet: str, row: int, column: int, text: str, reason: str) -> None:
                loose.write(
                    json.dumps([sheet, cell_ref(row, column), text, reason], ensure_ascii=False) + "\n"
                )
                counts[LOOSE] += 1

            def add_formula(sheet: str, cell: str, text: str) -> None:
                formulas.write(json.dumps([sheet, cell, text], ensure_ascii=False) + "\n")
                counts[FORMULAS] += 1

            book = _open(source)
            try:
                extras = (
                    ooxml.read_workbook(source.path, add_formula) if source.sniff.format == "xlsx" else {}
                )
                base = (
                    ["the workbook contains macros; they were not run"]
                    if MACROS in source.sniff.flags
                    else []
                )
                with _calamine("workbook"):
                    sheets = list(book.sheets_metadata)
                for info in sheets:
                    if info.typ != SheetTypeEnum.WorkSheet:
                        continue  # chart and dialog sheets hold no cells; macro sheets are code
                    state = visibility(info.visible)
                    with _calamine("worksheet"):  # the rows come from calamine as _read goes
                        sheet = self._read(_worksheet(book, info.name), state, extras.get(info.name), spill)
                    if sheet is not None:
                        yield from self._tables(sheet, spill, base, add_loose)
                    spill.seek(0)
                    spill.truncate()
            finally:
                book.close()

            if counts[LOOSE]:
                loose.seek(0)
                meta = TableMeta.from_headers(LOOSE, {"workbook": LOOSE}, LOOSE_HEADERS)
                yield ExtractedTable(meta, record_batches(meta.columns, _spilled(loose, _loose_row)))
            if counts[FORMULAS]:
                formulas.seek(0)
                warnings = []
                uncached = sum(e.uncached for e in extras.values())
                unexpanded = sum(e.unexpanded for e in extras.values())
                if uncached:
                    warnings.append(
                        f"{_count(uncached, 'formula')} without a saved result: those cells are empty in the tables"
                        " (the file was written by a program that does not calculate)"
                    )
                if unexpanded:
                    warnings.append(f"{_count(unexpanded, 'shared formula')} could not be expanded")
                meta = TableMeta.from_headers(FORMULAS, {"workbook": FORMULAS}, FORMULA_HEADERS, warnings)
                yield ExtractedTable(meta, record_batches(meta.columns, _spilled(formulas, _formula_row)))

    # ------------------------------------------------------------------------------------------------ reading
    def _read(
        self,
        sheet: CalamineSheet,
        visibility: str | None,
        extra: ooxml.SheetExtras | None,
        spill: IO[bytes],
    ) -> _Sheet | None:
        if sheet.start is None or sheet.end is None:
            return None
        (_, start_col), (end_row, end_col) = sheet.start, sheet.end
        if (end_row + 1) * (end_col - start_col + 1) > self.max_cells:
            raise ParseError(
                SHEET_TOO_LARGE,
                f"a sheet spans more than {self.max_cells} cells (rows from the top x used columns)",
            )

        # Pass 1: occupancy (error values count: calamine reads them as empty strings).
        masks: list[int] = []
        width = 0
        for row in sheet.iter_rows():
            width = max(width, len(row))
            mask, bit = 0, 1
            for value in row:  # is_blank, inlined: this runs for every cell
                if value.__class__ is not str or (value and not value.isspace()):
                    mask |= bit
                bit <<= 1
            masks.append(mask)
        row_offset, col_offset = end_row + 1 - len(masks), start_col
        errors: dict[int, list[tuple[int, str]]] = {}
        for (r, c), text in (extra.errors if extra is not None else {}).items():
            i, j = r - row_offset, c - col_offset
            if 0 <= i < len(masks) and 0 <= j < width:
                errors.setdefault(i, []).append((j, text))
                masks[i] |= 1 << j
        merges: list[Merge] = []
        for (r0, c0), (r1, c1) in sheet.merged_cell_ranges or []:
            last_row, last_col = min(r1 - row_offset, len(masks) - 1), min(c1 - col_offset, width - 1)
            m = Merge(r0 - row_offset, c0 - col_offset, last_row, last_col)
            if m.r0 < 0 or m.c0 < 0 or m.r0 > m.r1 or m.c0 > m.c1 or (m.r0, m.c0) == (m.r1, m.c1):
                continue  # outside the used area (its first cell is empty), or a single cell
            if masks[m.r0] >> m.c0 & 1:  # a range shows its first cell's value; an empty one shows nothing
                merges.append(m)
                span = ((1 << (m.c1 - m.c0 + 1)) - 1) << m.c0
                for i in range(m.r0, m.r1 + 1):
                    masks[i] |= span
        blocks = [Block(*b) for b in islands(masks)]

        # Pass 2: every block's rows, as Bronze text, into the spill; its first rows also as kinds.
        covering: dict[int, list[Merge]] = {}
        for m in merges:
            for i in range(m.r0, m.r1 + 1):
                covering.setdefault(i, []).append(m)
        firsts: dict[Merge, Value] = {}
        starts: dict[int, list[Block]] = {}
        for block in blocks:
            starts.setdefault(block.r0, []).append(block)
        active: list[Block] = []
        for i, row in enumerate(sheet.iter_rows()):
            active = [b for b in active if b.r1 >= i] + starts.get(i, [])
            if not active:
                continue
            values = list(row) + [""] * (width - len(row))
            for j, text in errors.get(i, ()):
                if is_blank(values[j]):
                    values[j] = text
            own = masks[i]
            for m in covering.get(i, ()):
                if i == m.r0:
                    firsts[m] = values[m.c0]
                for j in range(m.c0, m.c1 + 1):
                    if (i, j) != (m.r0, m.c0):
                        values[j] = firsts[m]
                        own &= ~(1 << j)
            for block in active:
                cells = values[block.c0 : block.c1 + 1]
                texts = list(map(cell_text, cells))
                mask = (own >> block.c0) & ((1 << block.width) - 1)
                if i in covering:
                    block.own[i - block.r0] = mask
                block.offsets.append(spill.tell())
                spill.write(json.dumps(texts, ensure_ascii=False).encode("utf-8") + b"\n")
                if len(block.sample) < SAMPLE_ROWS:
                    block.sample.append(SampleRow(texts, [value_kind(v) for v in cells], mask))
        return _Sheet(sheet.name, visibility, row_offset, col_offset, blocks, merges)

    # ------------------------------------------------------------------------------------------------- tables
    def _tables(
        self, sheet: _Sheet, spill: IO[bytes], base_warnings: Sequence[str], add_loose: LooseSink
    ) -> Iterator[ExtractedTable]:
        laid_out: list[tuple[Block, TableLayout]] = []
        for block in sheet.blocks:
            layout = table_layout(block, sheet.merges)
            if layout is None:
                _loose(sheet, block, block.height, OUTSIDE, spill, add_loose)
            else:
                _loose(sheet, block, layout.start, PREAMBLE, spill, add_loose)
                laid_out.append((block, layout))
        for n, (block, layout) in enumerate(laid_out, start=1):
            first, last = block.r0 + layout.start + sheet.row_offset, block.r1 + sheet.row_offset
            left = get_column_letter(block.c0 + sheet.col_offset + 1)
            right = get_column_letter(block.c1 + sheet.col_offset + 1)
            locator: dict[str, LocatorValue] = {
                "sheet": sheet.name,
                "range": f"{left}{first + 1}:{right}{last + 1}",
                "header_rows": layout.header_rows,
            }
            warnings = list(base_warnings)
            if sheet.visibility:
                locator["visibility"] = sheet.visibility
                warnings.append(f"from a {sheet.visibility.replace('_', ' ')} sheet")
            if layout.start:
                warnings.append(f"{_count(layout.start, 'row')} above the table moved to {LOOSE}")
            if layout.header_rows:
                header = block.sample[layout.start : layout.start + layout.header_rows]
                headers = header_names([r.texts for r in header])
            else:
                headers = [None] * block.width
                warnings.append("no header row found; columns are numbered")
            data = block.r0 + layout.start + layout.header_rows  # header merges only shape the column names
            inside = [
                m for m in sheet.merges if block.r0 <= m.r0 <= block.r1 and block.c0 <= m.c0 <= block.c1
            ]
            if merged := sum(1 for m in inside if m.r1 >= data):
                ranges = _count(merged, "merged cell range")
                warnings.append(f"{ranges} in the rows: each cell a range covers repeats its value")
            name = sheet.name if n == 1 else f"{sheet.name} ({n})"
            meta = TableMeta.from_headers(name, locator, headers, warnings)
            batch_rows = max(1, min(BATCH_ROWS, CELLS_PER_BATCH // block.width))
            rows = _rows(sheet, block, layout.start + layout.header_rows, spill, left, right)
            yield ExtractedTable(meta, record_batches(meta.columns, rows, batch_rows=batch_rows))


def _spilled_row(block: Block, k: int, spill: IO[bytes]) -> list[str | None]:
    spill.seek(block.offsets[k])
    texts: list[str | None] = json.loads(spill.readline())
    return texts


def _rows(sheet: _Sheet, block: Block, skip: int, spill: IO[bytes], left: str, right: str) -> Iterator[Row]:
    for k in range(skip, block.height):
        row = block.r0 + k + sheet.row_offset + 1
        yield _spilled_row(block, k, spill), row_locator(sheet=f"{sheet.name}!{left}{row}:{right}{row}")


def _loose(
    sheet: _Sheet, block: Block, rows: int, reason: str, spill: IO[bytes], add_loose: LooseSink
) -> None:
    """The first ``rows`` rows of a block, cell by cell (each merged range once), to cells outside tables."""
    for k in range(rows):
        own = block.own.get(k, -1)  # -1: every bit set (no merged range in the row)
        for j, text in enumerate(_spilled_row(block, k, spill)):
            if text is not None and own >> j & 1:
                add_loose(
                    sheet.name, block.r0 + k + sheet.row_offset, block.c0 + j + sheet.col_offset, text, reason
                )
