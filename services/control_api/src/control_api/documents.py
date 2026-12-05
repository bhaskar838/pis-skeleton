"""The text of a document as chunks for the tenant's documents store (P1-T7e, ADR-0029).

A document read by the ``documents`` parser (ADR-0028) gives its tables and one ``text`` dataset: every text block in
reading order, with its page or slide, kind and level. ``registry.index_documents`` reads that dataset from Bronze
and writes ``documents.document`` and ``documents.chunk``; this module holds the parts that need no database:

* which datasets are a document's text, and which of their columns hold what;
* reading the text dataset's Parquet parts in batches (ranged GETs, never the whole object at once);
* :class:`Chunker`, which turns rows into chunks: one per block, a long block cut into pieces of at most
  ``MAX_CHUNK_CHARS`` at a space, control characters replaced, and the whole document capped at the panel setting
  ``wheels.documents_index_max_chars``. It also picks the title and counts pages, blocks and characters.

Text is kept as the parser read it (plan D8); only control characters, which Postgres cannot store (NUL) or which
would break the search snippets' markers, become spaces.
"""

from __future__ import annotations

import re
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pyarrow.parquet as pq

from dcs_common.objects import open_ranged

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

INDEXER_VERSION = "1"
# Parser families whose datasets are a document's: schema_snapshot.parser "documents/1" or "images/1"
# (ADR-0028, ADR-0030).
DOCUMENT_PARSERS = ["documents", "images"]
TEXT_CONTENT = "text"  # source_locator.content of a document's text dataset
UNIT_COLUMNS = ("page", "slide")
ROW_NUMBER = "__dcs_row_number"
LOCATOR = "__dcs_source_locator"
MAX_CHUNK_CHARS = 4000  # a chunk's text; well inside Postgres' tsvector limits (16,383 positions, 1 MB)
TITLE_MAX = 512
READ_BATCH_ROWS = 1024
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class TextDatasetError(Exception):
    """A dataset marked as a document's text does not have the text dataset's columns."""


@dataclass(frozen=True)
class TextColumns:
    """Which columns of a text dataset hold what (from its registered schema snapshot)."""

    unit: str | None  # "page" or "slide"; None for flowing documents (Word, ODT, RTF, HTML)
    level: bool

    @classmethod
    def of(cls, snapshot: dict[str, Any]) -> TextColumns:
        names = {c.get("name") for c in snapshot.get("columns", []) if isinstance(c, dict)}
        if not {"kind", "text"} <= names:
            raise TextDatasetError("the text dataset has no kind and text columns")
        unit = next((u for u in UNIT_COLUMNS if u in names), None)
        return cls(unit, "level" in names)

    def read(self) -> list[str]:
        """The Parquet columns to read, in a fixed order."""
        return [
            *([self.unit] if self.unit else []),
            "kind",
            *(["level"] if self.level else []),
            "text",
            ROW_NUMBER,
            LOCATOR,
        ]


def text_batches(
    s3: S3Client, bucket: str, parts: list[tuple[str, int]], columns: TextColumns
) -> Generator[list[dict[str, Any]]]:
    """The text dataset's rows, part by part, ``READ_BATCH_ROWS`` at a time."""
    wanted = columns.read()
    for key, size in parts:
        reader = pq.ParquetFile(open_ranged(s3, bucket, key, size))
        present = set(reader.schema_arrow.names)
        names = [n for n in wanted if n in present]
        for batch in reader.iter_batches(batch_size=READ_BATCH_ROWS, columns=names):
            yield batch.to_pylist()


def split_text(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Pieces of at most ``limit`` characters, each cut at the last whitespace before the limit (or at the limit
    when a piece has none)."""
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = limit
        while cut > 0 and not rest[cut].isspace():
            cut -= 1
        if cut == 0:
            cut = limit
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        pieces.append(rest)
    return pieces


def _number(value: Any) -> int | None:
    """A page, slide or level written as digits; anything else is unknown."""
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 9 else None


@dataclass
class Chunker:
    """Rows of a text dataset in, chunk records out (``(ordinal, block, part, page, kind, level, text, locator)``),
    with the document's counts and title kept along the way."""

    columns: TextColumns
    max_chars: int
    chunks: int = 0
    blocks: int = 0
    chars: int = 0
    pages: int | None = None
    truncated: bool = False
    title: str | None = None
    _heading: str | None = field(default=None, repr=False)

    def add(self, rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        records: list[tuple[Any, ...]] = []
        for row in rows:
            if self.truncated:
                break
            text = _CONTROL.sub(" ", row.get("text") or "").strip()
            block = row.get(ROW_NUMBER)
            if not text or not isinstance(block, int) or block < 1:
                continue
            room = self.max_chars - self.chars
            if room <= 0:
                self.truncated = True
                break
            if len(text) > room:
                text, self.truncated = text[:room].rstrip(), True
            kind = str(row.get("kind") or "text")
            page = _number(row.get(self.columns.unit)) if self.columns.unit else None
            level = _number(row.get("level")) if self.columns.level else None
            self.blocks += 1
            self.chars += len(text)
            if page is not None:
                self.pages = max(self.pages or 0, page)
            self._name(kind, text)
            for part, piece in enumerate(split_text(text), start=1):
                self.chunks += 1
                records.append((self.chunks, block, part, page, kind, level, piece, row.get(LOCATOR)))
        return records

    def _name(self, kind: str, text: str) -> None:
        if self.title is None and kind == "title":
            self.title = text[:TITLE_MAX]
        elif self._heading is None and kind == "section_header":
            self._heading = text[:TITLE_MAX]

    @property
    def name(self) -> str | None:
        """The document's title block, else its first heading."""
        return self.title or self._heading
