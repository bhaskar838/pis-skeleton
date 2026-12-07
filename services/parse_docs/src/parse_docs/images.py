"""``images/1`` (P1-T7b, SPEC §5.7 "Images", ADR-0030): PNG, JPEG, TIFF, WebP, HEIC, BMP and GIF → the text in them by
OCR, the tables in that text, and an invoice's or receipt's fields as candidate key-value rows.

1. **Opening.** Pillow opens the image with the decoder of the sniffed format only (HEIC through ``pi-heif``). A frame
   of more than 100 million pixels, or a TIFF of more than 50 pages, is ``IMAGE_TOO_LARGE``: sizes are checked from
   the headers, before any pixel is decoded, so a decompression bomb is refused cheaply. An image the decoder cannot
   read (damaged, truncated) is ``CORRUPT_FILE``.
2. **Pages.** A TIFF's frames are its pages. Other formats' extra frames (an animation, a burst) are not pages: the
   first frame is read, and a warning says how many were left.
3. **Each page** is turned upright (EXIF orientation), flattened onto white, converted to grey or RGB, and sized for
   OCR: a longer side above 4,500 pixels is scaled down; a small image (longer side under 1,000 pixels) is read at
   double size. Vertical ruling lines are painted out: Tesseract's Hindi model reads them as Devanagari strokes.
4. **Reading.** The pages become a PDF at 216 dpi, which Docling renders at one image pixel per OCR pixel, and
   Docling's PDF pipeline reads it as it reads a scan (``parse_docs.engine``): layout model, TableFormer, Tesseract
   (English and Hindi) over the whole page.
5. **OCR noise.** A table's ruling lines read as ``|`` (or as an unmatched bracket) at the edges of cells and lines;
   those characters are removed there. Nothing else in the text is changed (plan D8).
6. **Output.** The tables, then ``fields`` when the text is an invoice, a receipt or a bill (``parse_docs.fields``),
   then ``text``. Rows are located as in a PDF (``page=1,block=3``; a TIFF's frame is its page). An image without
   any text is ``NO_TABLES_FOUND``.
"""

from __future__ import annotations

import math
import re
import tempfile
import warnings
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import numpy.typing as npt
from PIL import Image, ImageOps, UnidentifiedImageError

from parse_docs.fields import fields_table, find_fields
from parse_docs.model import Document, EngineFailedError
from parse_docs.output import document_tables
from parse_docs.parser import DEFAULT_OCR_LANGUAGES, Engine, default_engine
from parse_worker.contracts import CORRUPT_FILE, IMAGE_TOO_LARGE, NO_TABLES_FOUND
from parse_worker.formats.base import ExtractedTable, ParseError, ParseSource
from parse_worker.formats.documents import ImagesRoute

MAX_FRAME_PIXELS = 100_000_000  # an A3 page scanned at 600 dpi is 70 M; a 48 MP phone photo 48 M
MAX_PAGES = 50  # pages of one TIFF
MAX_SIDE = 4_500  # scanned beyond ~380 dpi an A4 page gains nothing for OCR, and costs time and memory
SMALL_SIDE = 1_000  # thumbnails and receipts photographed from afar
OCR_DPI = 216  # Docling renders PDF pages at 3 × 72 dpi
PAGED = frozenset({"tiff"})
DECODERS = {
    "png": "PNG",
    "jpeg": "JPEG",
    "tiff": "TIFF",
    "webp": "WEBP",
    "heic": "HEIF",
    "bmp": "BMP",
    "gif": "GIF",
}
DEEP = frozenset({"I", "I;16", "I;16B", "I;16L", "I;16N"})  # 16- and 32-bit grey (scanners)
DARK = 160  # grey level below which a pixel is ink (mid-grey rulings included)
MIN_RULE = 80  # pixels: the shortest vertical line taken for a ruling, on small images
MAX_RULE_WIDTH = 8  # pixels: the thickest line taken for a ruling (2.7 pt at 216 dpi), on narrow images
_EDGE = re.compile(r"^[\s|¦]+|[\s|¦]+$")
_DECODE_ERRORS = (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError, IndexError)


def _heif() -> None:
    try:
        from pi_heif import register_heif_opener
    except ImportError:
        raise ParseError(CORRUPT_FILE, "no HEIC decoder in this sandbox") from None
    register_heif_opener()


def _pages(image: Image.Image, fmt: str, max_pages: int) -> tuple[int, list[str]]:
    frames = int(getattr(image, "n_frames", 1))
    if fmt in PAGED:
        if frames > max_pages:
            raise ParseError(
                IMAGE_TOO_LARGE, f"the image has {frames:,} pages; at most {max_pages:,} are read"
            )
        return frames, []
    if frames > 1:
        return 1, [f"only the first of the image's {frames:,} frames was read"]
    return 1, []


def _check(image: Image.Image, max_pixels: int) -> None:
    width, height = image.size
    if width * height > max_pixels:
        raise ParseError(
            IMAGE_TOO_LARGE,
            f"a frame of {width:,} × {height:,} pixels is more than the {max_pixels:,} read at once",
        )


def _page(image: Image.Image, max_side: int) -> tuple[Image.Image, float]:
    """The current frame upright, opaque, in grey or RGB, at most ``max_side`` pixels long; and its resolution."""
    long = max(image.size)
    if image.format == "JPEG" and long > max_side:
        scale = max_side / long
        image.draft(
            None, (math.ceil(image.width * scale), math.ceil(image.height * scale))
        )  # decode at 1/2, 1/4…
    page = ImageOps.exif_transpose(image)
    if page.mode in DEEP:
        page = page.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    elif page.mode == "F":
        page = page.convert("L")
    if page.mode in ("RGBA", "LA", "PA") or (page.mode == "P" and "transparency" in page.info):
        rgba = page.convert("RGBA")
        page = Image.new("RGB", rgba.size, "white")
        page.paste(rgba, mask=rgba.getchannel("A"))
    if page.mode not in ("L", "RGB"):
        page = page.convert("L" if page.mode == "1" else "RGB")
    long = max(page.size)
    if long > max_side:
        scale = max_side / long
        size = (max(1, round(page.width * scale)), max(1, round(page.height * scale)))
        page = page.resize(size, Image.Resampling.LANCZOS, reducing_gap=3.0)
    return unrule(page), OCR_DPI / 2 if long < SMALL_SIDE else OCR_DPI


def runs(mask: npt.NDArray[np.bool_], length: int, axis: int) -> npt.NDArray[np.bool_]:
    """The pixels that lie on a run of at least ``length`` set pixels, down the columns (axis 0) or along the rows
    (axis 1)."""
    if axis == 1:
        return runs(mask.T, length, 0).T
    height, width = mask.shape
    if length > height:
        return np.zeros_like(mask)
    sums = np.zeros((height + 1, width), dtype=np.int32)
    np.cumsum(mask, axis=0, dtype=np.int32, out=sums[1:])
    starts = np.zeros((height + 1, width), dtype=np.int32)
    starts[: height - length + 1] = (
        sums[length:] - sums[:-length]
    ) == length  # a full run starts in this row
    cover = np.cumsum(starts, axis=0, dtype=np.int32)
    behind = np.vstack([np.zeros((length, width), dtype=np.int32), cover[: height - length]])
    covered: npt.NDArray[np.bool_] = (cover[:height] - behind) > 0
    return covered


def unrule(page: Image.Image) -> Image.Image:
    """Vertical ruling lines painted out (white). Tesseract's Hindi model reads a table's vertical lines as a danda
    or a vowel sign and garbles the cells beside them; horizontal lines stay, for the table model. A ruling is ink
    taller than a twelfth of the page, which no letter of body text is, and thin: a dark area (a logo, a filled box,
    the table under a photographed receipt) is left as it is."""
    grey = np.asarray(page if page.mode == "L" else page.convert("L"))
    tall = runs(grey < DARK, max(MIN_RULE, grey.shape[0] // 12), axis=0)
    rules = tall & ~runs(tall, max(MAX_RULE_WIDTH, grey.shape[1] // 250) + 1, axis=1)
    if not rules.any():
        return page
    pixels = np.array(page)
    pixels[rules] = 255
    return Image.fromarray(pixels, mode=page.mode)


def write_pdf(
    path: Path,
    fmt: str,
    out: Path,
    *,
    max_pixels: int = MAX_FRAME_PIXELS,
    max_pages: int = MAX_PAGES,
    max_side: int = MAX_SIDE,
) -> list[str]:
    """Write the image's pages to ``out`` as a PDF, one page at a time (one frame in memory); return warnings."""
    import pypdfium2 as pdfium

    if fmt == "heic":
        _heif()
    # Pillow's own bomb check (a warning past the limit, an error past twice it), set for this image only.
    previous, Image.MAX_IMAGE_PIXELS = Image.MAX_IMAGE_PIXELS, max_pixels
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path, formats=[DECODERS[fmt]]) as image:
                count, notes = _pages(image, fmt, max_pages)
                pdf = pdfium.PdfDocument.new()
                try:
                    for n in range(count):
                        image.seek(n)
                        _check(image, max_pixels)
                        page, dpi = _page(image, max_side)
                        single = out.with_name(f"page-{n}.pdf")
                        page.save(single, "PDF", resolution=dpi)
                        part = pdfium.PdfDocument(single)
                        pdf.import_pages(part)
                        part.close()
                        single.unlink()
                    pdf.save(out)
                finally:
                    pdf.close()
    except ParseError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ParseError(
            IMAGE_TOO_LARGE, f"the image has more than the {max_pixels:,} pixels read at once"
        ) from None
    except _DECODE_ERRORS as exc:
        raise ParseError(CORRUPT_FILE, f"the image cannot be decoded ({type(exc).__name__})") from None
    finally:
        Image.MAX_IMAGE_PIXELS = previous
    return notes


def clean(text: str) -> str:
    """``| 250.00 |`` → ``250.00``; ``[Total`` → ``Total``. Ruling lines read as characters, at the edges only."""
    text = _EDGE.sub("", text)
    if text.startswith("[") and "]" not in text:
        text = text[1:].lstrip()
    if text.endswith("]") and "[" not in text:
        text = text[:-1].rstrip()
    return text


def clean_document(doc: Document) -> None:
    doc.blocks = [replace(block, text=text) for block in doc.blocks if (text := clean(block.text))]
    for grid in doc.tables:
        grid.rows = [[clean(cell) for cell in row] for row in grid.rows]


@dataclass
class ImagesParser(ImagesRoute):
    """The parse-docs sandbox's ``images`` parser; the router knows it as ``ImagesRoute``."""

    engine: Engine | None = None
    use_default_engine: bool = True
    max_pixels: int = MAX_FRAME_PIXELS
    max_pages: int = MAX_PAGES
    max_side: int = MAX_SIDE

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        doc = self.read(source.path, source.sniff.format, source.ocr_languages)
        clean_document(doc)
        if not doc.tables and not doc.blocks:
            detail = "no text was found in the image"
            if doc.warnings:
                detail += f" ({'; '.join(doc.warnings)})"
            raise ParseError(NO_TABLES_FOUND, detail)
        candidates, notes = find_fields(doc)
        yield from document_tables(doc, [fields_table(candidates, notes)] if candidates else [])

    def read(self, path: Path, fmt: str, languages: Sequence[str] = ()) -> Document:
        engine = self.engine if self.engine is not None or not self.use_default_engine else default_engine()
        if engine is None:
            raise ParseError(CORRUPT_FILE, "no OCR engine in this sandbox")
        with tempfile.TemporaryDirectory(prefix="image-") as work:
            pdf = Path(work) / "image.pdf"
            notes = write_pdf(
                path, fmt, pdf, max_pixels=self.max_pixels, max_pages=self.max_pages, max_side=self.max_side
            )
            try:
                doc = engine(pdf, "pdf", tuple(languages) or DEFAULT_OCR_LANGUAGES)
            except EngineFailedError as exc:
                raise ParseError(CORRUPT_FILE, f"the image cannot be read ({exc})") from None
        doc.warnings[:0] = notes
        return doc
