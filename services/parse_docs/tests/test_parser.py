"""The documents parser without Docling (P1-T7a, ADR-0028): PDF checks, the pdfplumber fallback, engine failures,
routing and the parse-docs registry. Docling itself is exercised in the image (``test_image.py``)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from parse_docs.model import Block, Document, EngineFailedError, Grid
from parse_docs.parser import DEFAULT_OCR_LANGUAGES, DocumentsParser, check_pdf
from parse_docs.plumber import grid, paragraphs
from parse_docs.registry import registry
from parse_docs.testing import line, make_pdf, ruled_table, snapshot_file, text
from parse_worker.contracts import PARSE_DOCS_TASK_QUEUE, SniffResult
from parse_worker.formats.base import ParseError, ParseSource
from parse_worker.formats.documents import DOCUMENT_FORMATS, DocumentsRoute, parser_queue
from parse_worker.formats.registry import default_registry
from parse_worker.pipeline import route_decision
from parse_worker.testing import snapshot

PDF = SniffResult("pdf", "application/pdf", ".pdf")
DOCX = SniffResult("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx")


def write(tmp_path: Path, data: bytes) -> Path:
    path = tmp_path / "input"
    path.write_bytes(data)
    return path


def plumber_parse(path: Path) -> list[dict[str, object]]:
    return snapshot(DocumentsParser(use_default_engine=False).parse(ParseSource(path, PDF)))


# ------------------------------------------------------------------------------------------------ routing
def test_documents_route_to_the_parse_docs_queue() -> None:
    for fmt in sorted(DOCUMENT_FORMATS):
        route = route_decision(SniffResult(fmt, "x", f".{fmt}"), default_registry())
        assert (route.parser, route.queue, route.reason) == ("documents", PARSE_DOCS_TASK_QUEUE, None)
    csv = route_decision(SniffResult("text", "text/plain", ".csv"), default_registry())
    assert csv.parser == "delimited" and csv.queue is None


def test_the_main_sandbox_refuses_a_document_job() -> None:
    with pytest.raises(ParseError) as caught:
        list(DocumentsRoute().parse(ParseSource(Path("unused"), PDF)))
    assert caught.value.reason == "UNSUPPORTED_FORMAT"
    assert parser_queue(DocumentsRoute()) == PARSE_DOCS_TASK_QUEUE
    assert parser_queue(default_registry().get("delimited")) is None


def test_the_parse_docs_registry_holds_the_documents_and_images_parsers_only() -> None:
    docs = registry()
    assert docs.names == ["documents", "images"]
    parser = docs.get("documents")
    assert isinstance(parser, DocumentsParser) and isinstance(parser, DocumentsRoute)
    assert docs.choose(SniffResult("text", "text/plain", ".csv")) is None


# ---------------------------------------------------------------------------------------------- PDF checks
def test_a_pdf_pdfium_cannot_open_is_corrupt(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as caught:
        check_pdf(write(tmp_path, b"%PDF-1.4\nnot really a pdf\n"))
    assert (caught.value.reason, caught.value.detail) == ("CORRUPT_FILE", "the PDF cannot be opened")


def test_a_pdf_without_pages_is_corrupt(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as caught:
        plumber_parse(write(tmp_path, make_pdf([])))
    assert caught.value.reason == "CORRUPT_FILE"


# ------------------------------------------------------------------------------------------ the fallback
def test_paragraphs_break_on_gaps_wider_than_a_line() -> None:
    lines = [
        {"text": "First line", "top": 10, "bottom": 20},
        {"text": "  wraps here ", "top": 22, "bottom": 32},
        {"text": "", "top": 34, "bottom": 44},
        {"text": "New paragraph", "top": 60, "bottom": 70},
    ]
    assert paragraphs(lines) == ["First line wraps here", "New paragraph"]


def test_plumber_grids_are_padded_and_flattened() -> None:
    found = grid([["Net\namount", None], ["1", "2", "3"], [None, ""]], page=2)
    assert found is not None
    assert (found.page, found.rows, found.header_rows) == (2, [["Net amount", "", ""], ["1", "2", "3"]], None)
    assert grid([[None, ""]], page=1) is None


def test_the_fallback_reads_ruled_tables_and_paragraphs(tmp_path: Path) -> None:
    page1 = text(72, 780, "Quarterly report", 16) + text(72, 750, "Sales grew in the north.")
    page1 += text(72, 736, "Second line of the paragraph.") + text(72, 700, "Another paragraph.")
    page1 += ruled_table(72, 650, [120, 80, 80], [["Region", "Q1", "Q2"], ["North", "1,200", "1,350"]])
    page2 = ruled_table(72, 780, [120, 80, 80], [["Region", "Q1", "Q2"], ["East", "700", "720"]])
    got = plumber_parse(write(tmp_path, make_pdf([page1, page2 + text(72, 700, "Closing words.")])))
    table, words = got
    assert table["name"] == "page 1 table 1" and table["locator"] == {"page": 1, "table": 1, "last_page": 2}
    assert table["warnings"][0] == (
        "no layout model in this sandbox: read without layout analysis, so only ruled tables were found"
    )
    assert [r["Region"] for r in table["rows"]] == ["North", "East"]
    assert [r["text"] for r in words["rows"]] == [
        "Quarterly report",
        "Sales grew in the north. Second line of the paragraph.",
        "Another paragraph.",
        "Closing words.",
    ]


def test_the_fallback_counts_pages_without_a_text_layer(tmp_path: Path) -> None:
    drawing = line(
        72, 700, 300, 700
    )  # a page with ink but no text, as a scan without OCR looks to pdfplumber
    got = plumber_parse(write(tmp_path, make_pdf([text(72, 780, "Cover"), drawing, ""])))
    assert got[0]["warnings"][1] == "2 pages without a text layer (scanned) could not be read"
    with pytest.raises(ParseError, match="scanned") as caught:
        plumber_parse(write(tmp_path, make_pdf([drawing])))
    assert caught.value.reason == "NO_TABLES_FOUND"


# ------------------------------------------------------------------------------------------- engines
def fixed_engine(doc: Document | Exception) -> object:
    def engine(path: Path, fmt: str, languages: Sequence[str]) -> Document:
        if isinstance(doc, Exception):
            raise doc
        return doc

    return engine


def test_an_engine_result_becomes_the_datasets(tmp_path: Path) -> None:
    doc = Document(
        "fake", None, blocks=[Block(None, "title", None, "Memo")], tables=[Grid(None, [["a"], ["1"]], 1)]
    )
    parser = DocumentsParser(engine=fixed_engine(doc))  # type: ignore[arg-type]
    got = snapshot(parser.parse(ParseSource(write(tmp_path, b"PK"), DOCX)))
    assert [t["name"] for t in got] == ["table 1", "text"]


def test_the_engine_reads_in_the_jobs_ocr_languages(tmp_path: Path) -> None:
    """ADR-0040: the panel's languages come with the job; a job that names none gets the image's own."""
    seen: list[tuple[str, ...]] = []
    doc = Document("fake", None, blocks=[Block(None, "text", None, "नमस्ते")])

    def engine(path: Path, fmt: str, languages: Sequence[str]) -> Document:
        seen.append(tuple(languages))
        return doc

    parser = DocumentsParser(engine=engine)
    path = write(tmp_path, b"PK")
    list(parser.parse(ParseSource(path, DOCX, ocr_languages=("hin",))))
    list(parser.parse(ParseSource(path, DOCX)))
    assert seen == [("hin",), DEFAULT_OCR_LANGUAGES] and DEFAULT_OCR_LANGUAGES == ("eng", "hin")


def test_when_the_engine_fails_on_a_pdf_the_fallback_reads_it(tmp_path: Path) -> None:
    parser = DocumentsParser(engine=fixed_engine(EngineFailedError("conversion failure")))  # type: ignore[arg-type]
    got = snapshot(parser.parse(ParseSource(write(tmp_path, make_pdf([text(72, 780, "Hello")])), PDF)))
    assert got[0]["warnings"] == [
        "the layout model could not read the file (conversion failure): read without layout analysis, so only "
        "ruled tables were found"
    ]
    assert got[0]["rows"][0]["text"] == "Hello"


def test_when_the_engine_fails_on_another_format_the_file_is_corrupt(tmp_path: Path) -> None:
    parser = DocumentsParser(engine=fixed_engine(EngineFailedError("conversion failure")))  # type: ignore[arg-type]
    with pytest.raises(ParseError) as caught:
        list(parser.parse(ParseSource(write(tmp_path, b"PK"), DOCX)))
    assert (caught.value.reason, caught.value.detail) == (
        "CORRUPT_FILE",
        "the document cannot be read (conversion failure)",
    )


def test_without_an_engine_only_pdfs_can_be_read(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as caught:
        list(DocumentsParser(use_default_engine=False).parse(ParseSource(write(tmp_path, b"PK"), DOCX)))
    assert caught.value.reason == "CORRUPT_FILE"


def test_docling_is_not_installed_in_the_workspace() -> None:
    """The workspace and the main images never install the ``docling`` extra (ADR-0028)."""
    assert DocumentsParser()._engine() is None


def test_the_snapshot_helper_parses_a_copy_and_reports_reasons(tmp_path: Path) -> None:
    pdf = tmp_path / "memo.pdf"
    pdf.write_bytes(make_pdf([text(72, 780, "Hello")]))
    got = snapshot_file(pdf)
    assert isinstance(got, list) and got[0]["rows"][0]["text"] == "Hello"
    assert not (tmp_path / "document.pdf").exists()  # the input's directory is never written to
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\n")
    assert snapshot_file(broken) == {"reason": "CORRUPT_FILE", "detail": "the PDF cannot be opened"}
    csv = tmp_path / "data.csv"
    csv.write_text("a,b\n1,2\n", encoding="utf-8")
    assert snapshot_file(csv) == {"format": "text", "reason": "UNSUPPORTED_FORMAT"}
