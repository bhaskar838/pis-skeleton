"""The images parser without Docling (P1-T7b, ADR-0030): routing, pages written for OCR (resolution, orientation,
transparency, depth, rulings), frames, size limits, damaged files, OCR noise and the datasets. A stand-in engine
renders the PDF it is handed; Docling and Tesseract read the corpus in the image (``test_image.py``)."""

from __future__ import annotations

import io
import struct
import sys
import tempfile
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pypdfium2 as pdfium
import pytest
from PIL import Image

from parse_docs.images import ImagesParser, clean, unrule
from parse_docs.model import Block, Document, EngineFailedError, Grid
from parse_docs.parser import DEFAULT_OCR_LANGUAGES
from parse_docs.registry import registry
from parse_worker.contracts import PARSE_DOCS_TASK_QUEUE, SniffResult
from parse_worker.formats.base import ParseError, ParseSource
from parse_worker.formats.documents import IMAGE_FORMATS, ImagesRoute, parser_queue
from parse_worker.formats.registry import default_registry
from parse_worker.pipeline import route_decision
from parse_worker.testing import snapshot

SNIFF = {
    "png": SniffResult("png", "image/png", ".png"),
    "jpeg": SniffResult("jpeg", "image/jpeg", ".jpg"),
    "tiff": SniffResult("tiff", "image/tiff", ".tiff"),
    "gif": SniffResult("gif", "image/gif", ".gif"),
    "webp": SniffResult("webp", "image/webp", ".webp"),
    "heic": SniffResult("heic", "image/heic", ".heic"),
}
SOME_TEXT = Document("test", "page", blocks=[Block(1, "text", None, "hello", (10, 10, 60, 20))])


@dataclass
class Renderer:
    """A stand-in engine: renders each page of the PDF it is handed at 216 dpi, and returns ``doc``."""

    doc: Document = field(default_factory=lambda: Document("test", "page", list(SOME_TEXT.blocks)))
    sizes: list[tuple[float, float]] = field(default_factory=list)
    pages: list[Image.Image] = field(default_factory=list)
    languages: list[tuple[str, ...]] = field(default_factory=list)

    def __call__(self, path: Path, fmt: str, languages: Sequence[str]) -> Document:
        assert fmt == "pdf"
        self.languages.append(tuple(languages))
        pdf = pdfium.PdfDocument(path)
        for page in pdf:
            width, height = page.get_size()
            self.sizes.append((round(width, 1), round(height, 1)))
            self.pages.append(page.render(scale=3).to_pil().convert("L"))
        pdf.close()
        return self.doc


def write(tmp_path: Path, image: Image.Image, fmt: str, **options: object) -> Path:
    path = tmp_path / "input"
    image.save(path, fmt, **options)
    return path


def parse(path: Path, fmt: str, engine: Renderer | None = None, **limits: int) -> list[dict[str, object]]:
    parser = ImagesParser(engine=engine or Renderer(), use_default_engine=False, **limits)  # type: ignore[arg-type]
    return snapshot(parser.parse(ParseSource(path, SNIFF[fmt])))


def reason(path: Path, fmt: str, engine: Renderer | None = None, **limits: int) -> tuple[str, str]:
    with pytest.raises(ParseError) as caught:
        parse(path, fmt, engine, **limits)
    return caught.value.reason, caught.value.detail


# ------------------------------------------------------------------------------------------------ routing
def test_images_route_to_the_parse_docs_queue_under_their_own_name() -> None:
    for fmt in sorted(IMAGE_FORMATS):
        route = route_decision(SniffResult(fmt, "x", f".{fmt}"), default_registry())
        assert (route.parser, route.queue, route.reason) == ("images", PARSE_DOCS_TASK_QUEUE, None)
    avif = route_decision(SniffResult("avif", "image/avif", ".avif"), default_registry())
    assert (avif.parser, avif.reason) == (None, "UNSUPPORTED_FORMAT")  # no AVIF decoder (ADR-0030)


def test_the_main_sandbox_refuses_an_image_job_and_parse_docs_reads_it() -> None:
    with pytest.raises(ParseError) as caught:
        list(ImagesRoute().parse(ParseSource(Path("unused"), SNIFF["png"])))
    assert caught.value.reason == "UNSUPPORTED_FORMAT"
    assert parser_queue(ImagesRoute()) == PARSE_DOCS_TASK_QUEUE
    images = registry().get("images")
    assert isinstance(images, ImagesParser) and isinstance(images, ImagesRoute)
    assert registry().choose(SNIFF["heic"]).name == "images"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------------------------- pages
def test_pages_are_written_for_ocr_one_image_pixel_per_ocr_pixel(tmp_path: Path) -> None:
    engine = Renderer()
    parse(write(tmp_path, Image.new("L", (1654, 2339), 255), "PNG"), "png", engine)
    assert engine.sizes == [(551.3, 779.7)]  # 216 dpi: Docling renders at 3 × 72
    assert abs(engine.pages[0].width - 1654) <= 1 and abs(engine.pages[0].height - 2339) <= 1

    small = Renderer()
    parse(write(tmp_path, Image.new("L", (600, 400), 255), "PNG"), "png", small)
    assert small.sizes == [(400.0, 266.7)]  # 108 dpi: read at double size

    large = Renderer()
    parse(write(tmp_path, Image.new("RGB", (9000, 6000), "white"), "JPEG"), "jpeg", large)
    assert large.sizes == [(1500.0, 1000.0)]  # scaled to 4,500 pixels long


def test_pages_are_read_in_the_jobs_ocr_languages(tmp_path: Path) -> None:
    """ADR-0040: the panel's languages come with the job; a job that names none gets the image's own."""
    engine = Renderer()
    parser = ImagesParser(engine=engine, use_default_engine=False)  # type: ignore[arg-type]
    path = write(tmp_path, Image.new("L", (600, 400), 255), "PNG")
    list(parser.parse(ParseSource(path, SNIFF["png"], ocr_languages=("hin",))))
    list(parser.parse(ParseSource(path, SNIFF["png"])))
    assert engine.languages == [("hin",), DEFAULT_OCR_LANGUAGES]


def test_exif_orientation_turns_the_page_upright(tmp_path: Path) -> None:
    upright = Image.new("L", (300, 600), 255)
    upright.paste(0, (0, 0, 300, 100))  # a black band at the top of the upright page
    exif = Image.Exif()
    exif[0x0112] = 6  # stored turned a quarter anticlockwise: "turn 90° clockwise to view"
    engine = Renderer()
    parse(write(tmp_path, upright.rotate(90, expand=True), "JPEG", exif=exif), "jpeg", engine)
    page = engine.pages[0]
    assert page.width < page.height  # portrait again
    assert (
        page.getpixel((page.width // 2, 20)) < 64 and page.getpixel((page.width // 2, page.height - 20)) > 192
    )


def test_transparent_images_are_read_on_white(tmp_path: Path) -> None:
    clear = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    clear.paste((0, 0, 0, 255), (100, 100, 200, 200))
    engine = Renderer()
    parse(write(tmp_path, clear, "WEBP", lossless=True), "webp", engine)
    page = engine.pages[0]
    assert page.getpixel((5, 5)) > 240 and page.getpixel((page.width // 2 - 50, page.height // 2)) < 32


def test_sixteen_bit_scans_keep_their_greys(tmp_path: Path) -> None:
    deep = Image.new("I;16", (400, 300), 32768)
    engine = Renderer()
    parse(write(tmp_path, deep, "TIFF"), "tiff", engine)
    assert 120 <= engine.pages[0].getpixel((200, 150)) <= 136


def test_vertical_rulings_are_painted_out_and_letters_and_horizontal_lines_stay() -> None:
    page = Image.new("L", (1000, 1200), 255)
    page.paste(0, (500, 100, 503, 1100))  # a table's vertical ruling
    page.paste(0, (100, 600, 900, 603))  # a horizontal ruling
    page.paste(0, (200, 200, 206, 260))  # a letter's stroke, 60 pixels tall
    page.paste(90, (700, 700, 950, 1150))  # a dark area: a logo, a photo, a filled box
    out = np.asarray(unrule(page))
    assert (out[100:600, 500:503] == 255).all() and (out[604:1100, 500:503] == 255).all()
    assert (out[600:603, 100:499] == 0).all()
    assert (out[200:260, 200:206] == 0).all()
    assert (out[700:1150, 700:950] == 90).all()
    dim = Image.new("L", (800, 1000), 100)  # a photo taken in poor light: dark all over
    assert (np.asarray(unrule(dim)) == 100).all()
    blank = Image.new("RGB", (100, 100), "white")
    assert unrule(blank) is blank


# --------------------------------------------------------------------------------------------- frames
def test_a_tiffs_frames_are_its_pages_and_other_frames_are_left_with_a_warning(tmp_path: Path) -> None:
    frames = [Image.new("L", (1200, 1600), 255) for _ in range(3)]
    engine = Renderer()
    parse(write(tmp_path, frames[0], "TIFF", save_all=True, append_images=frames[1:]), "tiff", engine)
    assert len(engine.sizes) == 3

    animation = [Image.new("L", (200, 200), shade) for shade in (0, 255)]
    gif = Renderer()
    out = parse(write(tmp_path, animation[0], "GIF", save_all=True, append_images=animation[1:]), "gif", gif)
    assert len(gif.sizes) == 1
    assert out[0]["warnings"] == ["only the first of the image's 2 frames was read"]


def test_too_many_pages_or_pixels_is_image_too_large(tmp_path: Path) -> None:
    frames = [Image.new("L", (100, 100), 255) for _ in range(3)]
    path = write(tmp_path, frames[0], "TIFF", save_all=True, append_images=frames[1:])
    assert reason(path, "tiff", max_pages=2) == (
        "IMAGE_TOO_LARGE",
        "the image has 3 pages; at most 2 are read",
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 12_000, 12_000, 8, 0, 0, 0, 0)
    bomb = tmp_path / "bomb"
    bomb.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b""))
        + chunk(b"IEND", b"")
    )
    assert reason(bomb, "png") == (
        "IMAGE_TOO_LARGE",
        "the image has more than the 100,000,000 pixels read at once",
    )
    limit_before = Image.MAX_IMAGE_PIXELS
    assert (
        reason(write(tmp_path, Image.new("L", (150, 100)), "PNG"), "png", max_pixels=10_000)[0]
        == "IMAGE_TOO_LARGE"
    )
    assert limit_before == Image.MAX_IMAGE_PIXELS  # Pillow's own limit is put back


def test_damaged_images_and_missing_decoders_are_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = io.BytesIO()
    Image.effect_noise((800, 600), 64).save(whole, "JPEG")
    cut = tmp_path / "cut"
    cut.write_bytes(whole.getvalue()[: len(whole.getvalue()) // 3])
    assert reason(cut, "jpeg") == ("CORRUPT_FILE", "the image cannot be decoded (OSError)")
    junk = tmp_path / "junk"
    junk.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    assert reason(junk, "png")[0] == "CORRUPT_FILE"
    monkeypatch.setitem(sys.modules, "pi_heif", None)  # the decoder is not installed
    assert reason(junk, "heic") == ("CORRUPT_FILE", "no HEIC decoder in this sandbox")


def test_no_engine_a_failing_engine_and_an_image_without_text(tmp_path: Path) -> None:
    path = write(tmp_path, Image.new("L", (100, 100), 255), "PNG")
    with pytest.raises(ParseError) as caught:
        list(ImagesParser(use_default_engine=False).parse(ParseSource(path, SNIFF["png"])))
    assert (caught.value.reason, caught.value.detail) == ("CORRUPT_FILE", "no OCR engine in this sandbox")

    def failing(_path: Path, _fmt: str, _languages: Sequence[str]) -> Document:
        raise EngineFailedError("engine error RuntimeError")

    with pytest.raises(ParseError) as caught:
        list(ImagesParser(engine=failing).parse(ParseSource(path, SNIFF["png"])))
    assert (caught.value.reason, caught.value.detail) == (
        "CORRUPT_FILE",
        "the image cannot be read (engine error RuntimeError)",
    )

    noise_only = Document("test", "page", blocks=[Block(1, "text", None, " | ", (0, 0, 5, 5))])
    assert reason(path, "png", Renderer(noise_only)) == ("NO_TABLES_FOUND", "no text was found in the image")


def test_temporary_files_go_with_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    frames = [Image.new("L", (200, 200), 255) for _ in range(2)]
    parse(write(tmp_path, frames[0], "TIFF", save_all=True, append_images=frames[1:]), "tiff")
    assert list(scratch.iterdir()) == []


# ------------------------------------------------------------------------------------------- datasets
def test_ocr_noise_at_the_edges_of_cells_and_lines_is_removed() -> None:
    assert clean("| 250.00 |") == "250.00"
    assert clean("¦Qty") == "Qty"
    assert clean("[Total") == "Total" and clean("Amount]") == "Amount"
    assert clean("[1]") == "[1]" and clean("a | b") == "a | b"  # balanced, or inside: kept as read
    assert clean(" | ") == ""


def test_an_invoice_image_gives_its_tables_then_fields_then_text(tmp_path: Path) -> None:
    def b(text: str, left: float, top: float, width: float = 120) -> Block:
        return Block(1, "text", None, text, (left, top, left + width, top + 10))

    doc = Document(
        "test",
        "page",
        blocks=[
            b("Sharma Traders", 40, 30, 200),
            b("TAX INVOICE", 400, 30),
            b("Invoice No: INV-7", 380, 70, 140),
            b("Sub Total |", 380, 300, 60),
            b("| 1,000.00", 480, 300, 50),
            b("IGST 180.00", 380, 315, 120),
            b("Total 1,180.00", 380, 330, 120),
        ],
        tables=[
            Grid(1, [["Item", "Amount |"], ["Rice", "| 1,000.00"]], header_rows=1, box=(40, 150, 540, 200))
        ],
    )
    out = parse(write(tmp_path, Image.new("L", (1654, 2339), 255), "PNG"), "png", Renderer(doc))
    assert [t["name"] for t in out] == ["page 1 table 1", "fields", "text"]
    assert out[0]["columns"] == ["Item", "Amount"] and out[0]["rows"][0]["Amount"] == "1,000.00"
    fields = {r["field"]: r for r in out[1]["rows"]}  # type: ignore[union-attr]
    assert out[1]["locator"] == {"content": "fields"}
    assert fields["invoice_number"]["value"] == "INV-7"
    assert (
        fields["subtotal"]["value"] == "1,000.00" and fields["subtotal"]["evidence"] == "Sub Total 1,000.00"
    )
    assert fields["subtotal"]["check"] == "the line amounts add up to it"
    assert fields["total"]["check"] == "subtotal + taxes = total"
    assert fields["total"]["__dcs_source_locator"] == "page=1,line=5"
    assert out[1]["warnings"] == ["candidate values found by rules in the OCR text: check them before use"]
    assert (
        out[2]["rows"][3]["text"] == "Sub Total"
    )  # the text dataset keeps every block, cleaned at its edges
