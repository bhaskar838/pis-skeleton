"""A read document as Bronze tables (P1-T7a, ADR-0028): every table a dataset, then the running text as ``text``.

- **Tables** are named and located by where they sit: ``page 4 table 2`` (``page=4,table=2``), ``slide 3 table 1``,
  or ``table 7`` in flowing documents. Row locators add the row's number in the table as printed, header rows
  included (``page=4,table=2,row=3``).
- **Header rows** come from the engine when it marks them (Docling's table model, HTML ``<th>``), at most three,
  flattened to ``Parent / Child`` names as spreadsheets are (ADR-0020). When the engine cannot tell, the first row is
  a header if it reads differently from the rows below it (``formats.layout.is_header``, as for delimited text).
- **A table continued on the next page** under a repeated header (same columns, same header cells; the last table
  of one page and the first of the next) is one dataset. Each row keeps the locator of the page it is printed on.
- **Text** keeps the reading order: one row per block with its page (or slide), the engine's label for it and a
  heading's level. ``page=4,block=7`` counts blocks within the page; flowing documents count ``block=17`` from the
  start.

Cell and block texts are kept as the engine read them (plan D8); an empty cell is null.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from parse_docs.model import Document, Grid
from parse_worker.contracts import NO_TABLES_FOUND
from parse_worker.formats.base import (
    ExtractedTable,
    LocatorValue,
    ParseError,
    TableMeta,
    record_batches,
    row_locator,
)
from parse_worker.formats.layout import cell_kind, is_header

TEXT_TABLE = "text"
MAX_HEADER_ROWS = 3
HEADER_SAMPLE = 50  # rows below a candidate header that the heuristic looks at


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def header_count(grid: Grid) -> int:
    """How many top rows of the grid are column headers. A table always keeps at least one body row: a grid that is
    all header is read as data, so no value is lost."""
    rows = grid.rows
    if grid.header_rows is not None:
        count = min(grid.header_rows, MAX_HEADER_ROWS)
    elif len(rows) < 2:
        count = 0
    else:
        first = [cell_kind(cell) for cell in rows[0]]
        rest = [[cell_kind(cell) for cell in row] for row in rows[1 : 1 + HEADER_SAMPLE]]
        count = 1 if is_header(first, rest) else 0
    return count if count < len(rows) else 0


def column_names(header: list[list[str]], width: int) -> list[str | None]:
    """Header rows flattened per column: ``Q1 / Jan``. A cell spanning header rows appears once."""
    names: list[str | None] = []
    for j in range(width):
        parts: list[str] = []
        for row in header:
            text = " ".join(row[j].split())
            if text and (not parts or parts[-1] != text):
                parts.append(text)
        names.append(" / ".join(parts) or None)
    return names


@dataclass
class _Part:
    """One printed piece of a table: its grid, where it sits and how many header rows it has."""

    grid: Grid
    index: int  # the table's number within its page (or within the document, when not paged)
    header: int

    def header_cells(self) -> list[list[str]]:
        return [[" ".join(cell.split()) for cell in row] for row in self.grid.rows[: self.header]]


def _parts(doc: Document) -> list[list[_Part]]:
    """The document's tables in order, each as the list of its printed parts (more than one when continued)."""
    numbered: list[_Part] = []
    per_page: dict[int | None, int] = {}
    for n, grid in enumerate(doc.tables, start=1):
        if not grid.width or not any(cell.strip() for row in grid.rows for cell in row):
            continue  # nothing printed in it
        if doc.unit is None or grid.page is None:
            index = n
        else:
            index = per_page[grid.page] = per_page.get(grid.page, 0) + 1
        numbered.append(_Part(grid, index, header_count(grid)))
    tables: list[list[_Part]] = []
    for part in numbered:
        if tables and _continues(tables[-1][-1], part):
            tables[-1].append(part)
        else:
            tables.append([part])
    return tables


def _continues(prev: _Part, part: _Part) -> bool:
    """``part`` carries on ``prev``: the first table of the next page (so ``prev``, the table before it, was the last
    of its page), same width, the same header cells repeated."""
    a, b = prev.grid, part.grid
    if a.page is None or b.page is None or b.page != a.page + 1 or part.index != 1:
        return False
    if a.width != b.width or not prev.header or prev.header != part.header:
        return False
    return prev.header_cells() == part.header_cells()


@dataclass(frozen=True)
class PrintedTable:
    """One printed piece of a table as the datasets name it: where it is (``page``/``table``) and its grid."""

    where: dict[str, LocatorValue]
    header: int
    grid: Grid


def printed_tables(doc: Document) -> list[PrintedTable]:
    """Every printed table part with the locator its rows get in its dataset (``page=1,table=2``)."""
    return [
        PrintedTable(_locator_parts(doc.unit, part), part.header, part.grid)
        for parts in _parts(doc)
        for part in parts
    ]


def _locator_parts(unit: str | None, part: _Part) -> dict[str, LocatorValue]:
    if unit is None or part.grid.page is None:
        return {"table": part.index}
    return {unit: part.grid.page, "table": part.index}


def _name(unit: str | None, part: _Part) -> str:
    if unit is None or part.grid.page is None:
        return f"table {part.index}"
    return f"{unit} {part.grid.page} table {part.index}"


def _table(doc: Document, parts: list[_Part], warnings: list[str]) -> ExtractedTable:
    first = parts[0]
    width = first.grid.width
    headers = column_names(first.grid.rows[: first.header], width)
    locator = _locator_parts(doc.unit, first)
    if len(parts) > 1:
        last = parts[-1].grid.page
        if last is not None:
            locator["last_page" if doc.unit != "slide" else "last_slide"] = last
        warnings.append(f"continued over {_count(len(parts), doc.unit or 'part')} under a repeated header")
    if not first.header:
        warnings.append("no header row found; columns are numbered")
    if spans := sum(part.grid.spans for part in parts):
        warnings.append(
            f"{_count(spans, 'merged cell')} in the rows: each position a cell covers repeats its text"
        )
    meta = TableMeta.from_headers(_name(doc.unit, first), locator, headers, warnings)

    def rows() -> Iterator[tuple[list[str | None], str]]:
        for part in parts:
            where = _locator_parts(doc.unit, part)
            for r, row in enumerate(part.grid.rows[part.header :], start=part.header + 1):
                yield [cell or None for cell in row], row_locator(**where, row=r)

    return ExtractedTable(meta, record_batches(meta.columns, rows()))


def _text(doc: Document, warnings: list[str]) -> ExtractedTable:
    paged = doc.unit is not None
    headers: list[str | None] = [doc.unit, "kind", "level", "text"] if paged else ["kind", "level", "text"]
    meta = TableMeta.from_headers(TEXT_TABLE, {"content": "text"}, headers, warnings)

    def rows() -> Iterator[tuple[list[str | None], str]]:
        per_page: dict[int | None, int] = {}
        for n, block in enumerate(doc.blocks, start=1):
            level = None if block.level is None else str(block.level)
            if paged and doc.unit is not None and block.page is not None:
                k = per_page[block.page] = per_page.get(block.page, 0) + 1
                yield (
                    [str(block.page), block.kind, level, block.text],
                    row_locator(**{doc.unit: block.page}, block=k),
                )
            elif paged:
                yield [None, block.kind, level, block.text], row_locator(block=n)
            else:
                yield [block.kind, level, block.text], row_locator(block=n)

    return ExtractedTable(meta, record_batches(meta.columns, rows()))


Extra = Callable[[list[str]], ExtractedTable]  # builds one more dataset, given the warnings it carries


def document_tables(doc: Document, extra: Sequence[Extra] = ()) -> Iterator[ExtractedTable]:
    """Tables first, in document order, then any ``extra`` datasets (an image's ``fields``), then ``text``. The
    document's own warnings go on the first dataset."""
    tables = _parts(doc)
    has_text = any(block.text.strip() for block in doc.blocks)
    if not tables and not has_text and not extra:
        detail = "the document holds no text and no tables"
        if doc.warnings:
            detail += f" ({'; '.join(doc.warnings)})"
        raise ParseError(NO_TABLES_FOUND, detail)
    pending = list(doc.warnings)
    for parts in tables:
        warnings, pending = pending, []
        yield _table(doc, parts, warnings)
    for build in extra:
        warnings, pending = pending, []
        yield build(warnings)
    if has_text:
        doc.blocks = [block for block in doc.blocks if block.text.strip()]
        yield _text(doc, pending)
