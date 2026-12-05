"""The PDF fallback engine (P1-T7a, ADR-0028): pdfplumber reads the text layer and ruled tables.

Used when Docling cannot read a PDF. It has no layout model and no OCR, so it finds what the PDF itself draws:
tables made of ruling lines (``Page.find_tables``) and the text outside them, grouped into paragraphs where the gap
between two lines is larger than a line. A page with no text layer (a scan) gives nothing, and a warning counts such
pages. Line breaks inside a cell or a paragraph are where the page ended a line, not part of the value: they become
spaces.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from parse_docs.model import PAGE, Block, Document, Grid

ENGINE = "pdfplumber"
PARAGRAPH_GAP = 0.8  # a gap above a line wider than this share of the line's height starts a new paragraph


def _flat(text: str | None) -> str:
    return " ".join((text or "").split())


def paragraphs(lines: Iterable[Mapping[str, Any]]) -> list[str]:
    """Lines (``text``, ``top``, ``bottom`` as pdfplumber gives them) grouped into paragraphs by vertical gaps."""
    out: list[list[str]] = []
    prev: Mapping[str, Any] | None = None
    for line in lines:
        text = _flat(line.get("text"))
        if not text:
            continue
        if prev is None or float(line["top"]) - float(prev["bottom"]) > PARAGRAPH_GAP * (
            float(prev["bottom"]) - float(prev["top"])
        ):
            out.append([text])
        else:
            out[-1].append(text)
        prev = line
    return [" ".join(parts) for parts in out]


def grid(rows: list[list[str | None]], page: int) -> Grid | None:
    """A pdfplumber table as a grid: ragged rows padded, line breaks flattened; ``None`` when nothing is in it."""
    width = max((len(row) for row in rows), default=0)
    cells = [[_flat(cell) for cell in row] + [""] * (width - len(row)) for row in rows]
    cells = [row for row in cells if any(row)]
    if not cells or not width:
        return None
    return Grid(page, cells, header_rows=None)


def read_pdf(path: Path) -> Document:
    import pdfplumber

    doc = Document(ENGINE, PAGE)
    no_text = 0
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            number = int(page.page_number)
            if not page.chars:
                no_text += 1
            outside = page
            for table in page.find_tables():
                found = grid(table.extract(), number)
                if found is not None:
                    doc.tables.append(found)
                outside = outside.outside_bbox(table.bbox)
            for text in paragraphs(outside.extract_text_lines(return_chars=False)):
                doc.blocks.append(Block(number, "text", None, text))
            page.close()
    if no_text:
        pages = f"{no_text:,} page{'' if no_text == 1 else 's'}"
        doc.warnings.append(f"{pages} without a text layer (scanned) could not be read")
    return doc
