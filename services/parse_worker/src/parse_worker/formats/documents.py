"""Documents route to their own sandbox (P1-T7a, plan D3, ADR-0028).

PDF, Word (``.docx``, ``.doc``), RTF, OpenDocument text, PowerPoint (``.pptx``, ``.ppt``) and HTML are read by
Docling, pdfplumber and Tesseract, which need PyTorch and models of several GB. They live in the ``parse-docs``
image and its sandbox, not in this one, and their jobs go to the Temporal task queue ``parse-docs``.

Images (PNG, JPEG, TIFF, WebP, HEIC, BMP, GIF) are read the same way, by OCR (P1-T7b, ADR-0030), and go to the same
queue under their own parser name, ``images``.

This module is the routing half: the ``documents`` and ``images`` parsers as the router sees them (name, formats,
score, queue). The parsing halves are ``parse_docs.parser.DocumentsParser`` and ``parse_docs.images.ImagesParser``,
subclasses that the ``parse-docs`` sandbox registers under the same names. This sandbox never reads a document or an
image; a job that reaches it anyway is refused.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from parse_worker.contracts import PARSE_DOCS_TASK_QUEUE, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats.base import ExtractedTable, FormatParser, ParseError, ParseSource

DOCUMENT_FORMATS = frozenset({"pdf", "docx", "doc", "rtf", "odt", "pptx", "ppt", "html"})
IMAGE_FORMATS = frozenset({"png", "jpeg", "tiff", "webp", "heic", "bmp", "gif"})


@dataclass
class DocumentsRoute:
    name: str = "documents"
    version: str = "1"
    formats: frozenset[str] = DOCUMENT_FORMATS
    queue: str = PARSE_DOCS_TASK_QUEUE

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ParseError(UNSUPPORTED_FORMAT, "documents are read in the parse-docs sandbox")


@dataclass
class ImagesRoute(DocumentsRoute):
    name: str = "images"
    formats: frozenset[str] = IMAGE_FORMATS

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        raise ParseError(UNSUPPORTED_FORMAT, "images are read in the parse-docs sandbox")


def parser_queue(parser: FormatParser) -> str | None:
    """The task queue whose workers parse this family, or ``None`` for this worker's own sandbox."""
    queue = getattr(parser, "queue", None)
    return queue if isinstance(queue, str) and queue else None
