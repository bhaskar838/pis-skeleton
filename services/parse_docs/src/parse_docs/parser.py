"""``documents/1`` (P1-T7a, SPEC §5.7 "Documents", ADR-0028): PDF, Word, RTF, OpenDocument text, PowerPoint and
HTML → their tables as datasets and their running text as ``text``.

1. A PDF is opened with PDFium first: a password-protected one is ``ENCRYPTED_FILE``, one PDFium cannot open
   (damaged, truncated, without pages) is ``CORRUPT_FILE``. Nothing else is tried on such files.
2. Docling reads the file (``parse_docs.engine``): layout analysis and TableFormer for PDFs, Tesseract for text in
   images and scanned pages, its own readers for the other formats (legacy ``.doc``, ``.rtf`` and ``.ppt`` through
   LibreOffice first).
3. If Docling fails on a PDF, pdfplumber reads it instead (``parse_docs.plumber``) and the first dataset says so.
   Another format Docling cannot read is ``CORRUPT_FILE``.
4. ``parse_docs.output`` turns the result into tables. A document with neither text nor tables is
   ``NO_TABLES_FOUND``.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from parse_docs import plumber
from parse_docs.model import Document, EngineFailedError
from parse_docs.output import document_tables
from parse_worker.contracts import CORRUPT_FILE, ENCRYPTED_FILE
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource
from parse_worker.formats.documents import DocumentsRoute

Engine = Callable[[Path, str, Sequence[str]], Document]  # file, sniffed format, OCR languages
# The Tesseract languages installed in the parse-docs image: used when a job names none (ADR-0040).
DEFAULT_OCR_LANGUAGES: tuple[str, ...] = ("eng", "hin")


def check_pdf(path: Path) -> None:
    """Open the PDF with PDFium, or say why it cannot be read (PDFium refuses a PDF without pages too)."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    try:
        pdf = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as exc:
        if exc.err_code == pdfium_c.FPDF_ERR_PASSWORD:
            raise ParseError(ENCRYPTED_FILE, "the PDF needs a password to open") from None
        raise ParseError(CORRUPT_FILE, "the PDF cannot be opened") from None
    pdf.close()


def default_engine() -> Engine | None:
    """Docling where it is installed (the parse-docs image), otherwise none."""
    if importlib.util.find_spec("docling") is None:
        return None
    from parse_docs import engine

    return engine.read


@dataclass
class DocumentsParser(DocumentsRoute):
    """The parse-docs sandbox's ``documents`` parser; the router knows it as ``DocumentsRoute``."""

    engine: Engine | None = None
    use_default_engine: bool = True

    def _engine(self) -> Engine | None:
        if self.engine is not None or not self.use_default_engine:
            return self.engine
        return default_engine()

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt, path = source.sniff.format, source.path
        if fmt == "pdf":
            check_pdf(path)
        yield from document_tables(self.read(path, fmt, source.ocr_languages))

    def read(self, path: Path, fmt: str, languages: Sequence[str] = ()) -> Document:
        engine = self._engine()
        if engine is not None:
            try:
                return engine(path, fmt, tuple(languages) or DEFAULT_OCR_LANGUAGES)
            except EngineFailedError as exc:
                if fmt != "pdf":
                    raise ParseError(CORRUPT_FILE, f"the document cannot be read ({exc})") from None
                failure = f"the layout model could not read the file ({exc})"
        elif fmt == "pdf":
            failure = "no layout model in this sandbox"
        else:
            raise ParseError(CORRUPT_FILE, "no document engine for this format in this sandbox")
        try:
            doc = plumber.read_pdf(path)
        except Exception as exc:  # noqa: BLE001 - pdfminer raises many types on damaged files
            raise ParseError(CORRUPT_FILE, f"the PDF cannot be read ({type(exc).__name__})") from None
        doc.warnings.insert(0, f"{failure}: read without layout analysis, so only ruled tables were found")
        return doc
