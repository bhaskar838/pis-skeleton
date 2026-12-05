"""Docling as the document engine (P1-T7a, ADR-0028). Imported only where Docling is installed (the parse-docs image).

- **PDF:** Docling's standard pipeline: page layout model (Heron), TableFormer (accurate mode) for table structure,
  Tesseract (``eng`` + ``hin``) for text in bitmaps, which covers scanned pages. The models are baked into the image
  (``DCS_DOCLING_MODELS``); Hugging Face is never asked (``HF_HUB_OFFLINE``), and the sandbox has no network anyway.
- **Word, RTF, OpenDocument, PowerPoint, HTML:** Docling's own readers. Legacy ``.doc``, ``.rtf`` and ``.ppt`` go
  through LibreOffice first (Docling runs it headless with a throw-away profile and a time limit).
- The file is handed to Docling under a name with the sniffed extension, and only that format is allowed: Docling
  never guesses a different reader than routing chose.
- Body content only: page headers and footers (Docling's furniture layer) are left out, and so is text inside
  pictures. Each table's header rows are the leading rows whose cells Docling marks as column headers.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from parse_docs.model import PAGE, SLIDE, Block, Document, EngineFailedError, Grid
from parse_docs.output import MAX_HEADER_ROWS

ENGINE = "docling"
MODELS = "/opt/docling-models"
OCR_LANGUAGES = ["eng", "hin"]
SLIDE_FORMATS = frozenset({"pptx", "ppt"})


def _converter(fmt: str) -> tuple[Any, Any]:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        PdfPipelineOptions,
        TableFormerMode,
        TableStructureOptions,
        TesseractCliOcrOptions,
    )
    from docling.document_converter import DocumentConverter, PdfFormatOption

    input_format = InputFormat(fmt)
    threads = int(os.environ.get("DCS_DOCS_THREADS", "2"))
    pdf = PdfPipelineOptions(
        artifacts_path=os.environ.get("DCS_DOCLING_MODELS", MODELS),
        do_ocr=True,
        ocr_options=TesseractCliOcrOptions(lang=OCR_LANGUAGES),
        do_table_structure=True,
        table_structure_options=TableStructureOptions(mode=TableFormerMode.ACCURATE),
        accelerator_options=AcceleratorOptions(num_threads=threads, device=AcceleratorDevice.CPU),
    )
    converter = DocumentConverter(
        allowed_formats=[input_format],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf)},
    )
    return converter, input_format


def _named(path: Path, fmt: str) -> Path:
    """The input under a name Docling recognises: a hard link beside it (a copy where links are not possible)."""
    named = path.with_name(f"document.{fmt}")
    named.unlink(missing_ok=True)
    try:
        os.link(path, named)
    except OSError:
        shutil.copyfile(path, named)
    return named


def header_rows(grid: list[list[Any]]) -> int | None:
    """Leading rows whose filled cells (outside a first column of row labels) are all column headers, or into which
    a header cell above reaches down (``Team`` merged over two header rows, as Word marks only the first); ``None``
    when the table marks no header cell at all."""
    if not any(cell.column_header for row in grid for cell in row):
        return None
    count = 0
    for r, row in enumerate(grid):
        flagged = [cell.column_header for cell in row[1:] if cell.text.strip()]
        first = row[0] if row else None
        if first is not None and first.text.strip() and first.column_header:
            flagged.append(True)
        reaches_down = count > 0 and any(
            cell.column_header
            and cell.start_row_offset_idx < r
            and cell.end_row_offset_idx <= MAX_HEADER_ROWS
            for cell in row
        )
        if not reaches_down and (not flagged or not all(flagged)):
            break
        count += 1
    return count


def table_grid(item: Any, page: int | None) -> Grid | None:
    cells = item.data.grid
    if not cells or not cells[0]:
        return None
    rows = [[cell.text for cell in row] for row in cells]
    if not any(text.strip() for row in rows for text in row):
        return None
    header = header_rows(cells)
    body_start = header or 0
    spanning = {
        id(cell): cell
        for row in cells[body_start:]
        for cell in row
        if (cell.row_span > 1 or cell.col_span > 1) and cell.start_row_offset_idx >= body_start
    }
    return Grid(page, rows, header_rows=header, spans=len(spanning))


def read(path: Path, fmt: str) -> Document:
    from docling.datamodel.base_models import ConversionStatus
    from docling_core.types.doc import SectionHeaderItem, TableItem, TextItem

    try:
        converter, _ = _converter(fmt)
    except ValueError as exc:
        raise EngineFailedError("format not supported by the engine") from exc
    named = _named(path, fmt)
    try:
        result = converter.convert(named, raises_on_error=False)
    except Exception as exc:  # noqa: BLE001 - any engine failure falls back or quarantines; messages may quote the file
        raise EngineFailedError(f"engine error {type(exc).__name__}") from None
    finally:
        named.unlink(missing_ok=True)
    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
        raise EngineFailedError(f"conversion {result.status.value}")
    unit = PAGE if fmt == "pdf" else SLIDE if fmt in SLIDE_FORMATS else None
    doc = Document(ENGINE, unit)
    if result.status == ConversionStatus.PARTIAL_SUCCESS:
        failed = len(result.errors)
        doc.warnings.append(f"the engine could not read every part of the file ({failed:,} errors)")
    for item, _depth in result.document.iterate_items():
        prov = getattr(item, "prov", None) or []
        page = int(prov[0].page_no) if prov and unit is not None else None
        if isinstance(item, TableItem):
            found = table_grid(item, page)
            if found is not None:
                doc.tables.append(found)
        elif isinstance(item, TextItem) and item.text.strip():
            level = int(item.level) if isinstance(item, SectionHeaderItem) else None
            doc.blocks.append(Block(page, str(item.label.value), level, item.text))
    return doc
