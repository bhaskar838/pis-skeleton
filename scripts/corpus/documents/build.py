"""Builds the document corpus (P1-T7a, ADR-0028) in ``services/parse_docs/tests/corpus/``.

Runs inside the parse-docs image, which has LibreOffice, python-pptx and Pillow, plus a Devanagari font for the
scanned page (installed for the build only)::

    MSYS_NO_PATHCONV=1 docker run --rm --user 0 -v "$PWD:/work" -w /work dcs-pis/parse-docs:local bash -c \\
      "apt-get update -qq && apt-get install -y -qq fonts-lohit-deva >/dev/null &&
       python scripts/corpus/documents/build.py"

LibreOffice stamps creation times into what it writes, so rebuilt files differ in bytes; their content does not.
The goldens are snapshots of the parser's output, which does not depend on those stamps.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from parse_docs.testing import make_pdf, ruled_table, text
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.util import Inches, Pt

OUT = Path(__file__).resolve().parents[3] / "services" / "parse_docs" / "tests" / "corpus"
DEVANAGARI = "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf"
LATIN = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

REPORT = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Quarterly report</title></head><body>
<h1>Quarterly report</h1>
<p>Sales grew in the north. Total revenue was ₹ 12,40,000 against ₹ 10,95,500 a year earlier.</p>
<p>बिक्री उत्तर क्षेत्र में बढ़ी।</p>
<h2>Regional sales</h2>
<table border="1">
<thead><tr><th>Region</th><th>Q1</th><th>Q2</th></tr></thead>
<tbody>
<tr><td>North</td><td>1,200</td><td>1,350</td></tr>
<tr><td>South</td><td>980</td><td>1,010</td></tr>
<tr><td>West</td><td>1,105</td><td></td></tr>
</tbody></table>
<h2>Staff by quarter</h2>
<table border="1">
<thead><tr><th rowspan="2">Team</th><th colspan="2">2024</th></tr><tr><th>H1</th><th>H2</th></tr></thead>
<tbody><tr><td>Sales</td><td>12</td><td>14</td></tr><tr><td>Support</td><td>7</td><td>7</td></tr></tbody></table>
<p>Next steps:</p>
<ul><li>Open the Pune branch</li><li>Hire two engineers</li></ul>
</body></html>
"""

ENCRYPT = json.dumps(
    {
        "EncryptFile": {"type": "boolean", "value": "true"},
        "DocumentOpenPassword": {"type": "string", "value": "corpus-password"},
    }
)


def soffice(src: Path, target: str, work: Path) -> Path:
    """Convert with LibreOffice (HTML opened in Writer, not Writer/Web); the converted file."""
    subprocess.run(  # noqa: S603 - fixed arguments, our own files
        [  # noqa: S607
            "soffice",
            "--headless",
            "--infilter=HTML (StarWriter)",
            "--convert-to",
            target,
            "--outdir",
            str(work),
            str(src),
        ],
        check=True,
        capture_output=True,
        timeout=300,
    )
    return work / f"{src.stem}.{target.split(':', 1)[0]}"


def continued_pdf() -> bytes:
    """A ruled table printed over two pages under a repeated header, with text around it (drawn, not converted)."""
    header = ["Invoice", "Date", "Amount"]
    widths = [120, 100, 100]
    first = [header] + [[f"INV-{n:03d}", f"2024-01-{n:02d}", f"{n * 125:,}.00"] for n in range(1, 9)]
    second = [header] + [[f"INV-{n:03d}", f"2024-01-{n:02d}", f"{n * 125:,}.00"] for n in range(9, 13)]
    page1 = text(72, 780, "Invoice register", 16) + text(72, 750, "January invoices of the Pune branch.")
    page1 += ruled_table(72, 720, widths, first)
    page2 = ruled_table(72, 780, widths, second) + text(72, 680, "Totals are checked by the accounts team.")
    return make_pdf([page1, page2])


def slides(path: Path) -> None:
    deck = Presentation()
    first = deck.slides.add_slide(deck.slide_layouts[1])
    first.shapes.title.text = "Branch review"
    body = first.placeholders[1].text_frame
    body.text = "Pune opened in March"
    body.add_paragraph().text = "Two engineers hired"
    second = deck.slides.add_slide(deck.slide_layouts[5])
    second.shapes.title.text = "Headcount"
    rows = [["Team", "Staff"], ["Sales", "14"], ["Support", "7"]]
    table = second.shapes.add_table(3, 2, Inches(1), Inches(2), Inches(6), Inches(1.5)).table
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
            table.cell(r, c).text_frame.paragraphs[0].runs[0].font.size = Pt(16)
    deck.core_properties.author = "corpus"
    deck.save(str(path))


def scanned_pdf(path: Path) -> None:
    """One page that is only an image: printed English and Hindi lines, as a scanner would give them."""
    page = Image.new("L", (1240, 1754), 255)
    draw = ImageDraw.Draw(page)
    latin = ImageFont.truetype(LATIN, 40)
    hindi = ImageFont.truetype(DEVANAGARI, 44)
    draw.text((120, 160), "TAX INVOICE No. 4711", fill=0, font=latin)
    draw.text((120, 240), "Date: 12-03-2024", fill=0, font=latin)
    draw.text((120, 320), "Amount due: Rs. 1,234.50", fill=0, font=latin)
    draw.text((120, 420), "धन्यवाद", fill=0, font=hindi)
    page.save(path, "PDF", resolution=150)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        html = work / "report.html"
        html.write_text(REPORT, encoding="utf-8")
        (OUT / "report.html").write_text(REPORT, encoding="utf-8", newline="\n")
        for target, name in [
            ("pdf:writer_pdf_Export", "report.pdf"),
            ("docx:MS Word 2007 XML", "report.docx"),
            ("odt:writer8", "report.odt"),
            ("doc:MS Word 97", "report.doc"),
            ("rtf:Rich Text Format", "report.rtf"),
        ]:
            shutil.copyfile(soffice(html, target, work), OUT / name)
        locked = soffice(html, f"pdf:writer_pdf_Export:{ENCRYPT}", work / "locked")
        shutil.copyfile(locked, OUT / "encrypted.pdf")
    (OUT / "continued.pdf").write_bytes(continued_pdf())
    report = (OUT / "report.pdf").read_bytes()
    (OUT / "truncated.pdf").write_bytes(report[: len(report) // 3])
    slides(OUT / "slides.pptx")
    scanned_pdf(OUT / "scanned.pdf")
    for path in sorted(OUT.iterdir()):
        print(f"{path.name:16} {path.stat().st_size:>8,} bytes")


if __name__ == "__main__":
    main()
