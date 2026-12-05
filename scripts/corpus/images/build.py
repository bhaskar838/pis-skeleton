"""Builds the image corpus (P1-T7b, ADR-0030) in ``services/parse_docs/tests/corpus/``.

Runs inside the parse-docs image, with a Devanagari font and ``pillow-heif`` (which can write HEIC; the image itself
only has the ``pi-heif`` decoder) installed for the build only::

    MSYS_NO_PATHCONV=1 docker run --rm --user 0 -v "$PWD:/work" -w /work dcs-pis/parse-docs:local bash -c \\
      "apt-get update -qq && apt-get install -y -qq fonts-lohit-deva >/dev/null &&
       pip install -q --target /tmp/heif --no-deps pillow-heif &&
       PYTHONPATH=/tmp/heif python scripts/corpus/images/build.py"

Every file is drawn here, so the corpus holds no real person's or business's data: the names, GSTINs and phone
numbers are made up (the GSTINs carry valid check characters, as real ones do).
"""

from __future__ import annotations

import struct
import zlib
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parents[3] / "services" / "parse_docs" / "tests" / "corpus"
DEVANAGARI = "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf"
LATIN = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin(first14: str) -> str:
    """A made-up GSTIN with a valid check character."""
    total = 0
    for i, c in enumerate(first14):
        product = CHARS.index(c) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return first14 + CHARS[(36 - total % 36) % 36]


def font(size: int, path: str = LATIN) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def table(draw: ImageDraw.ImageDraw, x: int, y: int, widths: list[int], rows: list[list[str]], size: int) -> int:
    """A ruled table; numbers right-aligned. Returns the y below it."""
    height = int(size * 1.9)
    right = x + sum(widths)
    for r in range(len(rows) + 1):
        draw.line([(x, y + r * height), (right, y + r * height)], fill=0, width=2)
    edge = x
    for width in [0, *widths]:
        edge += width
        draw.line([(edge, y), (edge, y + height * len(rows))], fill=0, width=2)
    for r, row in enumerate(rows):
        left = x
        face = font(size, BOLD if r == 0 else LATIN)
        for width, cell in zip(widths, row, strict=True):
            numeric = r > 0 and cell.replace(",", "").replace(".", "").isdigit() and "." in cell
            if numeric:
                draw.text((left + width - 12, y + r * height + height // 2), cell, fill=0, font=face, anchor="rm")
            else:
                draw.text((left + 12, y + r * height + height // 2), cell, fill=0, font=face, anchor="lm")
            left += width
    return y + height * len(rows)


def invoice() -> Image.Image:
    """An A4 tax invoice scanned at 200 dpi: header fields, a ruled item table, GST totals that add up."""
    page = Image.new("L", (1654, 2339), 255)
    d = ImageDraw.Draw(page)
    d.text((120, 120), "Sharma Traders", fill=0, font=font(64, BOLD))
    d.text((1534, 130), "TAX INVOICE", fill=0, font=font(52, BOLD), anchor="ra")
    body = font(32)
    d.text((120, 220), "12 MG Road, Pune 411001", fill=0, font=body)
    d.text((120, 270), f"GSTIN: {gstin('27AAPFU0939F1Z')}", fill=0, font=body)
    d.text((120, 320), "Phone: +91 98200 12345", fill=0, font=body)
    d.text((1000, 220), "Invoice No: INV-2026-0042", fill=0, font=body)
    d.text((1000, 270), "Invoice Date: 05/12/2026", fill=0, font=body)
    d.text((1000, 320), "Due Date: 04/01/2027", fill=0, font=body)
    d.text((120, 440), "Bill To: Mehta Stores", fill=0, font=font(34, BOLD))
    d.text((120, 490), "45 Station Road, Nashik 422001", fill=0, font=body)
    d.text((120, 540), f"GSTIN: {gstin('27AABCM1234D1Z')}", fill=0, font=body)
    rows = [
        ["#", "Item", "HSN", "Qty", "Rate", "Amount"],
        ["1", "Basmati rice 5 kg", "1006", "2", "450.00", "900.00"],
        ["2", "Sunflower oil 1 L", "1512", "4", "150.00", "600.00"],
        ["3", "Toor dal 1 kg", "0713", "3", "120.00", "360.00"],
    ]
    bottom = table(d, 120, 660, [70, 560, 150, 110, 230, 294], rows, 32)
    labels = [("Sub Total", "1,860.00"), ("CGST @ 2.5%", "46.50"), ("SGST @ 2.5%", "46.50")]
    y = bottom + 60
    for label, value in labels:
        d.text((1000, y), label, fill=0, font=body)
        d.text((1534, y), value, fill=0, font=body, anchor="ra")
        y += 55
    d.line([(1000, y), (1534, y)], fill=0, width=2)
    d.text((1000, y + 20), "Grand Total", fill=0, font=font(36, BOLD))
    d.text((1534, y + 20), "Rs. 1,953.00", fill=0, font=font(36, BOLD), anchor="ra")
    d.text((120, y + 160), "Amount in words: One thousand nine hundred fifty-three rupees only", fill=0, font=body)
    d.text((120, y + 240), "धन्यवाद! फिर पधारें", fill=0, font=font(40, DEVANAGARI))
    return page


def receipt() -> Image.Image:
    """A till receipt, narrow, its items as text lines (no ruling), in English with a Hindi line."""
    page = Image.new("L", (720, 1400), 255)
    d = ImageDraw.Draw(page)
    body = font(30)
    d.text((360, 80), "ANNAPURNA SWEETS", fill=0, font=font(40, BOLD), anchor="mm")
    d.text((360, 140), "Shop 4, FC Road, Pune", fill=0, font=body, anchor="mm")
    d.text((360, 210), "CASH RECEIPT", fill=0, font=font(34, BOLD), anchor="mm")
    d.text((60, 290), "Receipt No: R-1187", fill=0, font=body)
    d.text((60, 340), "Date: 05/12/2026", fill=0, font=body)
    d.line([(60, 410), (660, 410)], fill=0, width=2)
    y = 440
    for item, value in [("Kaju katli 250 g", "180.00"), ("Samosa x 4", "60.00"), ("Masala chai x 2", "40.00")]:
        d.text((60, y), item, fill=0, font=body)
        d.text((660, y), value, fill=0, font=body, anchor="ra")
        y += 60
    d.line([(60, y + 10), (660, y + 10)], fill=0, width=2)
    d.text((60, y + 40), "TOTAL", fill=0, font=font(34, BOLD))
    d.text((660, y + 40), "280.00", fill=0, font=font(34, BOLD), anchor="ra")
    d.text((60, y + 120), "Paid by UPI", fill=0, font=body)
    d.text((360, y + 220), "धन्यवाद", fill=0, font=font(40, DEVANAGARI), anchor="mm")
    return page


def bill() -> Image.Image:
    """A bill whose total does not add up (the discount was not taken off), photographed sideways."""
    page = Image.new("RGB", (1240, 1600), (250, 248, 240))
    d = ImageDraw.Draw(page)
    body = font(34)
    d.text((100, 100), "Patil Hardware", fill=(20, 20, 20), font=font(56, BOLD))
    d.text((100, 190), "Bill No: 3321", fill=(20, 20, 20), font=body)
    d.text((700, 190), "Date: 02/12/2026", fill=(20, 20, 20), font=body)
    rows = [["Item", "Qty", "Rate", "Amount"], ["Hammer", "1", "350.00", "350.00"], ["Nails 1 kg", "2", "45.00", "90.00"]]
    bottom = table(d, 100, 300, [460, 140, 220, 220], rows, 34)
    y = bottom + 60
    for label, value in [("Sub Total", "440.00"), ("Discount", "40.00"), ("Total", "440.00")]:
        d.text((600, y), label, fill=(20, 20, 20), font=body)
        d.text((1140, y), value, fill=(20, 20, 20), font=body, anchor="ra")
        y += 60
    return page


def delivery_pages() -> list[Image.Image]:
    """Two pages of a delivery note: not an invoice or a receipt, so no fields; a ruled table on page 1."""
    first = Image.new("L", (1240, 1754), 255)
    d = ImageDraw.Draw(first)
    d.text((120, 140), "DELIVERY NOTE", fill=0, font=font(52, BOLD))
    d.text((120, 240), "Challan: DN-77", fill=0, font=font(30))
    d.text((120, 290), "Dispatched: 01/12/2026", fill=0, font=font(30))
    rows = [["Item", "Cartons", "Weight kg"], ["Rice", "12", "300"], ["Oil", "8", "96"]]
    table(d, 120, 400, [500, 230, 270], rows, 30)
    second = Image.new("L", (1240, 1754), 255)
    d = ImageDraw.Draw(second)
    d.text((120, 140), "Received in good condition.", fill=0, font=font(34))
    d.text((120, 220), "Checked by the stores team on arrival.", fill=0, font=font(34))
    return [first, second]


def sign() -> Image.Image:
    page = Image.new("RGB", (1200, 800), (255, 244, 200))
    d = ImageDraw.Draw(page)
    d.text((600, 220), "SHOP TIMINGS", fill=(90, 30, 10), font=font(80, BOLD), anchor="mm")
    d.text((600, 400), "Mon to Sat: 10 am to 8 pm", fill=(90, 30, 10), font=font(52), anchor="mm")
    d.text((600, 560), "दुकान का समय", fill=(90, 30, 10), font=font(60, DEVANAGARI), anchor="mm")
    return page


def notes() -> Image.Image:
    """Black text on a transparent background: read as if on white."""
    page = Image.new("RGBA", (1400, 700), (0, 0, 0, 0))
    d = ImageDraw.Draw(page)
    d.text((80, 100), "Meeting notes 3 December", fill=(0, 0, 0, 255), font=font(56, BOLD))
    d.text((80, 240), "Call the supplier about the rice order.", fill=(0, 0, 0, 255), font=font(44))
    d.text((80, 360), "Ask for the new price list.", fill=(0, 0, 0, 255), font=font(44))
    d.text((80, 480), "बैठक के नोट्स", fill=(0, 0, 0, 255), font=font(52, DEVANAGARI))
    return page


def png_header_only(width: int, height: int) -> bytes:
    """A PNG whose header claims ``width × height`` grey pixels, with almost no data: a decompression bomb's shape."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b"")


def exif_rotated(upright: Image.Image) -> bytes:
    """The picture stored sideways with EXIF orientation 6 ("turn 90° clockwise to view"), as phones save them."""
    exif = Image.Exif()
    exif[0x0112] = 6
    out = BytesIO()
    upright.rotate(90, expand=True).save(out, "JPEG", quality=92, exif=exif)
    return out.getvalue()


def main() -> None:
    import pillow_heif

    pillow_heif.register_heif_opener()
    OUT.mkdir(parents=True, exist_ok=True)
    invoice().save(OUT / "invoice.jpg", "JPEG", quality=90, dpi=(200, 200))
    receipt().save(OUT / "receipt.png", "PNG", optimize=True)
    (OUT / "rotated.jpg").write_bytes(exif_rotated(bill()))
    first, *rest = delivery_pages()
    first.save(OUT / "pages.tiff", "TIFF", save_all=True, append_images=rest, compression="tiff_lzw", dpi=(150, 150))
    sign().save(OUT / "photo.heic", "HEIF", quality=85)
    notes().save(OUT / "notes.webp", "WEBP", lossless=True)
    Image.new("L", (800, 600), 255).save(OUT / "blank.png", "PNG")
    (OUT / "huge.png").write_bytes(png_header_only(12_000, 12_000))
    scan = (OUT / "invoice.jpg").read_bytes()
    (OUT / "truncated.jpg").write_bytes(scan[: len(scan) // 3])
    for name in ("invoice.jpg", "receipt.png", "rotated.jpg", "pages.tiff", "photo.heic", "notes.webp", "blank.png",
                 "huge.png", "truncated.jpg"):
        print(f"{name:16} {(OUT / name).stat().st_size:>8,} bytes")


if __name__ == "__main__":
    main()
