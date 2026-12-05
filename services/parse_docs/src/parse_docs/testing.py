"""Test helpers for the documents parser (P1-T7a): a minimal PDF writer, and snapshots run inside the image.

``make_pdf`` writes PDFs with text in Helvetica (WinAnsi, no embedded font) and ruled lines: enough for pdfplumber's
text and table finding, without a PDF library. ``python -m parse_docs.testing FILE...`` prints, as one JSON object,
each file's snapshot (``parse_worker.testing.snapshot``) or its quarantine reason; the image tests run it inside the
parse-docs image, where Docling is installed, and compare it with the golden files.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PAGE_SIZE = (595, 842)  # A4 in points


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text(x: float, y: float, value: str, size: int = 11) -> str:
    """Draw ``value`` with its baseline at (x, y)."""
    return f"BT /F1 {size} Tf {x:g} {y:g} Td ({_escape(value)}) Tj ET\n"


def line(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"{x1:g} {y1:g} m {x2:g} {y2:g} l S\n"


def ruled_table(
    x: float, top: float, widths: Sequence[float], rows: Sequence[Sequence[str]], height: float = 18
) -> str:
    """A table drawn as a grid of lines with one text per cell, its top-left corner at (x, top)."""
    right = x + sum(widths)
    bottom = top - height * len(rows)
    ops = [line(x, top - height * r, right, top - height * r) for r in range(len(rows) + 1)]
    edge = x
    for width in [0.0, *widths]:
        edge += width
        ops.append(line(edge, top, edge, bottom))
    for r, row in enumerate(rows):
        left = x
        for width, cell in zip(widths, row, strict=True):
            if cell:
                ops.append(text(left + 3, top - height * (r + 1) + 5, cell, 9))
            left += width
    return "".join(ops)


def make_pdf(pages: Sequence[str]) -> bytes:
    """A PDF with one page per content stream; ``/F1`` is Helvetica."""
    count = len(pages)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(count))
        + b"] /Count %d >>" % count,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for i, content in enumerate(pages):
        stream = content.encode("cp1252")
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << /F1 3 0 R >> >> "
            b"/Contents %d 0 R >>" % (*PAGE_SIZE, 5 + 2 * i)
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def snapshot_file(path: Path) -> Any:
    """Sniff, route and parse one file as the parse-docs sandbox would; its snapshot or its quarantine reason."""
    from parse_docs.registry import registry
    from parse_worker.formats.base import ParseError, ParseSource
    from parse_worker.sniff import FileSource, extension_of, sniff
    from parse_worker.testing import snapshot

    sniffed = sniff(FileSource(path), extension_of(path.name))
    parser = registry().choose(sniffed)
    if parser is None:
        return {"format": sniffed.format, "reason": "UNSUPPORTED_FORMAT"}
    with tempfile.TemporaryDirectory() as work:
        local = Path(work) / "input"  # as in a sandbox job: a writable directory, no file name
        shutil.copyfile(path, local)
        try:
            return snapshot(parser.parse(ParseSource(local, sniffed)))
        except ParseError as exc:
            return {"reason": exc.reason, "detail": exc.detail}


def main(argv: Sequence[str]) -> None:
    print(json.dumps({Path(name).name: snapshot_file(Path(name)) for name in argv}, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])
