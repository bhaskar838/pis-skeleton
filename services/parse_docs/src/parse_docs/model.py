"""What a document engine hands the documents parser (P1-T7a, ADR-0028): text blocks in reading order and tables as
grids of cell texts. Docling and the pdfplumber fallback both fill this model, so tables and text come out of
Bronze the same way whichever engine read the file (``parse_docs.output``)."""

from __future__ import annotations

from dataclasses import dataclass, field

PAGE = "page"  # PDF pages (and an image's frames)
SLIDE = "slide"  # presentations: Docling numbers slides as pages


class EngineFailedError(Exception):
    """The engine could not read the file. The message is a fixed description, never text from the file."""


Box = tuple[float, float, float, float]  # left, top, right, bottom, in points from the page's top-left corner


@dataclass(frozen=True)
class Block:
    """One piece of running text. ``kind`` is the engine's label (``section_header``, ``text``, ``list_item``,
    ``caption``, …); ``level`` is a heading's level; ``page`` is where it starts (``None`` in flowing documents).
    ``box`` is where it is printed, when the engine knows (paged documents); it is not part of any dataset."""

    page: int | None
    kind: str
    level: int | None
    text: str
    box: Box | None = None


@dataclass
class Grid:
    """One table. Every row is as wide as the table; an empty cell is ``""``. A cell that spans several rows or
    columns repeats its text in each position it covers (what the reader sees), and ``spans`` counts such cells
    among the body rows. ``header_rows`` is how many top rows the engine marked as column headers, or ``None``
    when the engine cannot tell (the parser then decides, ``parse_docs.output.header_count``)."""

    page: int | None
    rows: list[list[str]]
    header_rows: int | None = None
    spans: int = 0
    box: Box | None = None  # where the table is printed, when the engine knows; not part of any dataset
    row_boxes: list[Box | None] = field(default_factory=list)  # where each row is printed, when known

    @property
    def width(self) -> int:
        return len(self.rows[0]) if self.rows else 0


@dataclass
class Document:
    """``unit`` says how the source is divided: ``page``, ``slide`` or ``None`` for flowing text (Word, HTML, …).
    ``warnings`` are about the file as a whole and go on the first dataset."""

    engine: str
    unit: str | None
    blocks: list[Block] = field(default_factory=list)
    tables: list[Grid] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
