"""What calamine does not give from an OOXML workbook (P1-T4b): formula text and error values.

calamine returns each cell's cached value; a formula's text and an error result (``#DIV/0!``, which calamine turns
into an empty cell) are only in the sheet XML. This module streams each worksheet part once through defusedxml with
DTDs forbidden (OOXML never has one, so no entity tricks reach the parser) and keeps only formula and error cells,
so memory stays flat. Shared formulas (``<f t="shared" si="0"/>``) are expanded relative to their first cell with
openpyxl's translator, as Excel shows them. Sheets whose XML holds no formula and no error are not parsed at all (a
byte scan finds out).

Workbooks too strange for this reader (no ``xl/workbook.xml``, missing relationships) simply get no extras; the
values still come from calamine.
"""

from __future__ import annotations

import posixpath
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring, iterparse
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import coordinate_to_tuple

WORKBOOK = "xl/workbook.xml"
WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
MAX_WORKBOOK_PART = 16 * 1024 * 1024  # workbook.xml and its relationships are small; larger ones are not read
SCAN_CHUNK = 1 << 20
# A formula element (``<f>``, ``<f t="shared" …>``, ``<x:f>``) or an error cell. A false hit (the text ":f " in an
# inline string) only costs a full parse; substring tests are an order of magnitude faster than a regex here.
_MARKERS = (b"<f>", b"<f ", b"<f/", b":f>", b":f ", b":f/", b't="e"')
# What zipfile and its decompressors raise on a damaged member: a broken deflate stream (zlib.error), a member cut
# short (EOFError), an unknown compression method (NotImplementedError), an encrypted member (RuntimeError).
_READ_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
    EOFError,
    NotImplementedError,
    RuntimeError,
    ParseError,
    DefusedXmlException,
    OSError,
    ValueError,
)


@dataclass
class SheetExtras:
    errors: dict[tuple[int, int], str] = field(default_factory=dict)  # 0-based (row, column) -> "#DIV/0!"
    formulas: int = 0
    uncached: int = 0  # formulas without a cached value (the file was not saved by a spreadsheet application)
    unexpanded: int = 0  # shared formulas that could not be expanded


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attr(elem: Element, name: str) -> str | None:
    """An attribute by local name, whatever its namespace (transitional and strict OOXML differ)."""
    for key, value in elem.attrib.items():
        if _local(key) == name:
            return value
    return None


def _small_xml(zf: zipfile.ZipFile, name: str) -> Element | None:
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_WORKBOOK_PART:
        return None
    root: Element = fromstring(zf.read(info), forbid_dtd=True)
    return root


def sheet_parts(zf: zipfile.ZipFile) -> dict[str, str]:
    """Sheet name -> worksheet part name (``xl/worksheets/sheet1.xml``)."""
    book, rels = _small_xml(zf, WORKBOOK), _small_xml(zf, WORKBOOK_RELS)
    if book is None or rels is None:
        return {}
    targets = {r.get("Id"): r.get("Target") or "" for r in rels if _local(r.tag) == "Relationship"}
    parts: dict[str, str] = {}
    for elem in book.iter():
        if _local(elem.tag) != "sheet":
            continue
        name, rid = elem.get("name"), _attr(elem, "id")
        target = targets.get(rid)
        if not name or not target:
            continue
        path = (
            target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
        )
        parts[name] = path
    return parts


def _has_extras(fh: IO[bytes]) -> bool:
    tail = b""
    while chunk := fh.read(SCAN_CHUNK):
        window = tail + chunk
        if any(marker in window for marker in _MARKERS):
            return True
        tail = chunk[-8:]
    return False


def _cells(fh: IO[bytes]) -> Iterator[Element]:
    """Every ``<c>`` element, with rows dropped from the tree once read (flat memory)."""
    parent: Element | None = None
    for event, elem in iterparse(fh, events=("start", "end"), forbid_dtd=True):
        tag = _local(elem.tag)
        if event == "start":
            if tag == "sheetData":
                parent = elem
            continue
        if tag == "c":
            yield elem
        elif tag == "row":
            elem.clear()
            if parent is not None:
                parent.remove(elem)


def read_sheet(fh: IO[bytes], sheet: str, formula: Callable[[str, str, str], None]) -> SheetExtras:
    """Report each formula as ``formula(sheet, cell, text)`` and collect error values."""
    extras = SheetExtras()
    shared: dict[str, tuple[str, str]] = {}  # si -> (formula text, its first cell)
    for cell in _cells(fh):
        ref = cell.get("r")
        if not ref:
            continue
        f = v = None
        for child in cell:
            name = _local(child.tag)
            if name == "f":
                f = child
            elif name == "v":
                v = child
        cached = v.text if v is not None else None
        if f is not None:
            text = f.text or ""
            if f.get("t") == "shared":
                si = f.get("si") or ""
                if text:
                    shared[si] = (text, ref)
                elif si in shared:
                    base, origin = shared[si]
                    try:
                        text = Translator("=" + base, origin=origin).translate_formula(ref)[1:]
                    except Exception:  # noqa: BLE001 - openpyxl raises several types on formulas it cannot parse
                        extras.unexpanded += 1
            if text:
                formula(sheet, ref, text)
                extras.formulas += 1
                if not cached:
                    extras.uncached += 1
        if cell.get("t") == "e" and cached:
            row, column = coordinate_to_tuple(ref)
            extras.errors[(row - 1, column - 1)] = cached
    return extras


def read_workbook(path: Path, formula: Callable[[str, str, str], None]) -> dict[str, SheetExtras]:
    """Extras for every worksheet that has any; ``formula`` is called for each formula cell, in sheet order."""
    out: dict[str, SheetExtras] = {}
    try:
        with zipfile.ZipFile(path) as zf:
            for sheet, part in sheet_parts(zf).items():
                try:
                    with zf.open(part) as fh:
                        if not _has_extras(fh):
                            continue
                    with zf.open(part) as fh:
                        out[sheet] = read_sheet(fh, sheet, formula)
                except KeyError:
                    continue  # a relationship to a part that is not there: calamine decides whether that matters
    except _READ_ERRORS:
        return {}  # calamine read the values; a part this reader cannot follow costs only the extras
    return out
