"""Test helpers for the ingest worker (imported by tests only; nothing here runs in production).

* ``make_cfb``   builds minimal OLE2 (Compound File Binary v3) files: 512-byte sectors, one FAT sector (files stay
  under 64 KiB), the directory as a right-sibling chain under the root, streams below 4096 bytes in the mini stream.
* ``FakeClamd``  an in-process clamd that speaks INSTREAM / VERSION / PING over TCP.
* ``FakeS3``     ``get_object`` with ``Range`` over in-memory objects.
* ``FakeParser`` a format parser plugin that yields the tables it was given (or fails as told).
* ``make_xls`` / ``make_ods``  minimal BIFF8 and OpenDocument workbooks; ``set_formula_results`` and
  ``share_formulas`` give an openpyxl .xlsx the saved results and shared formulas a spreadsheet application writes.
* ``snapshot``   a parser's output as plain data, for golden files (``tests/corpus/<family>/<file>.json``).
* ``make_dbf`` / ``make_fpt`` / ``make_dbt``  dBase, FoxPro and Visual FoxPro tables (``DbfField`` describes a
  field) and their FoxPro and dBase III/IV memo files, byte by byte.
* ``eicar()``    the EICAR anti-virus test string, assembled at run time so no source file contains it (desktop
  scanners would otherwise quarantine this file).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import re
import struct
import zipfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from parse_worker.contracts import SniffResult
from parse_worker.formats import ooxml
from parse_worker.formats.base import ExtractedTable, ParseSource, TableMeta, record_batches

# Reversed, with "~" standing in for the backslash.
_EICAR_REVERSED = "*H+H$!ELIF-TSET-SURIVITNA-DRADNATS-RACIE$}7)CC7)^P(45XZP~4[PA@%P!O5X"


def eicar() -> bytes:
    return _EICAR_REVERSED[::-1].replace("~", chr(92)).encode("ascii")


# ------------------------------------------------------------------------------------------------ OLE2 / CFB
MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
SECTOR, MINI, CUTOFF = 512, 64, 4096
FREE, END, FATSECT, NOSTREAM = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF
STORAGE, STREAM, ROOT = 1, 2, 5


def _entry(
    name: str, kind: int, *, child: int = NOSTREAM, right: int = NOSTREAM, start: int = END, size: int = 0
) -> bytes:
    raw = (name + "\0").encode("utf-16-le") if name else b""
    return struct.pack(
        "<64sHBBIII16sIQQIQ",
        raw.ljust(64, b"\0"),
        len(raw),
        kind,
        1,  # black
        NOSTREAM,  # left sibling
        right,
        child,
        bytes(16),
        0,
        0,
        0,
        start,
        size,
    )


def _sectors(blob: bytes, size: int) -> list[bytes]:
    blob = blob.ljust(-(-len(blob) // size) * size, b"\0") if blob else b""
    return [blob[i : i + size] for i in range(0, len(blob), size)]


def make_cfb(streams: dict[str, bytes], storages: tuple[str, ...] = ()) -> bytes:
    """A small OLE2 compound file. Names may be paths (``storage/stream``): the storages on the way are made."""
    given = [*streams, *storages]
    implied = [
        "/".join(parts[:i]) for parts in (name.split("/") for name in given) for i in range(1, len(parts))
    ]
    names = list(dict.fromkeys([*given, *implied]))
    ids = {name: i for i, name in enumerate(names, start=1)}
    children: dict[str, list[int]] = {}
    for name in names:
        children.setdefault(name.rpartition("/")[0], []).append(ids[name])

    def first_child(parent: str) -> int:
        kids = children.get(parent)
        return kids[0] if kids else NOSTREAM

    def right_of(name: str) -> int:
        siblings = children[name.rpartition("/")[0]]
        at = siblings.index(ids[name]) + 1
        return siblings[at] if at < len(siblings) else NOSTREAM

    fat = [FREE] * (SECTOR // 4)
    fat[0] = FATSECT
    data: list[bytes] = []  # sectors 1.. in order

    def place(chunks: list[bytes]) -> int:
        if not chunks:
            return END
        first = 1 + len(data)
        for i, chunk in enumerate(chunks):
            sid = first + i
            fat[sid] = sid + 1 if i < len(chunks) - 1 else END
            data.append(chunk)
        return first

    n_dir = -(-(1 + len(names)) * 128 // SECTOR)
    dir_first = place([bytes(SECTOR)] * n_dir)  # filled in at the end

    mini_stream, minifat = b"", [FREE] * (SECTOR // 4)
    starts: dict[str, tuple[int, int]] = {}
    for name, blob in streams.items():
        if len(blob) < CUTOFF:
            chunks = _sectors(blob, MINI)
            first = len(mini_stream) // MINI if chunks else END
            for i in range(len(chunks)):
                minifat[first + i] = first + i + 1 if i < len(chunks) - 1 else END
            mini_stream += b"".join(chunks)
            starts[name] = (first, len(blob))
    minifat_first = place([struct.pack("<128I", *minifat)]) if mini_stream else END
    root_start = place(_sectors(mini_stream, SECTOR))
    for name, blob in streams.items():
        if len(blob) >= CUTOFF:
            starts[name] = (place(_sectors(blob, SECTOR)), len(blob))
    if 1 + len(data) > SECTOR // 4:
        raise ValueError("test CFB too large for one FAT sector")

    entries = [_entry("Root Entry", ROOT, child=first_child(""), start=root_start, size=len(mini_stream))]
    for name in names:
        leaf = name.rpartition("/")[2]
        if name in streams:
            start, size = starts[name]
            entries.append(_entry(leaf, STREAM, right=right_of(name), start=start, size=size))
        else:
            entries.append(_entry(leaf, STORAGE, right=right_of(name), child=first_child(name)))
    used = b"".join(entries)
    spare = (n_dir * SECTOR - len(used)) // 128
    directory = used + b"".join(_entry("", 0) for _ in range(spare))  # unused slots point nowhere
    for i in range(n_dir):
        data[dir_first - 1 + i] = directory[i * SECTOR : (i + 1) * SECTOR]

    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII",
        MAGIC,
        bytes(16),
        0x3E,  # minor version
        3,  # major version: 512-byte sectors
        0xFFFE,  # little-endian
        9,  # sector shift
        6,  # mini sector shift
        bytes(6),
        0,  # directory sectors (always 0 in v3)
        1,  # FAT sectors
        dir_first,
        0,  # transaction signature
        CUTOFF,
        minifat_first,
        1 if mini_stream else 0,
        END,  # first DIFAT sector
        0,  # DIFAT sectors
    ) + struct.pack("<109I", 0, *([FREE] * 108))
    return header + struct.pack("<128I", *fat) + b"".join(data)


# ----------------------------------------------------------------------------------------- spreadsheet files
XLS_ERRORS = {"#NULL!": 0x00, "#DIV/0!": 0x07, "#VALUE!": 0x0F, "#REF!": 0x17, "#NAME?": 0x1D, "#NUM!": 0x24}


@dataclass(frozen=True)
class XlsError:
    text: str  # "#DIV/0!"


Cell = str | float | bool | dt.date | dt.timedelta | XlsError | None


@dataclass(frozen=True)
class Sheet:
    """A worksheet for :func:`make_xls` / :func:`make_ods`. ``merges`` are 0-based inclusive (r0, r1, c0, c1)."""

    name: str
    rows: Sequence[Sequence[Cell]]
    merges: Sequence[tuple[int, int, int, int]] = ()
    hidden: bool = False


def _record(kind: int, data: bytes) -> bytes:
    return struct.pack("<HH", kind, len(data)) + data


def _bof(kind: int) -> bytes:
    return _record(0x0809, struct.pack("<HHHHII", 0x0600, kind, 0x0DBB, 0x07CC, 0, 0x06))


def _xls_cell(r: int, c: int, value: Cell) -> bytes:
    if isinstance(value, bool):
        return _record(0x0205, struct.pack("<HHHBB", r, c, 0, int(value), 0))  # BOOLERR
    if isinstance(value, XlsError):
        return _record(0x0205, struct.pack("<HHHBB", r, c, 0, XLS_ERRORS[value.text], 1))
    if isinstance(value, int | float):
        return _record(0x0203, struct.pack("<HHHd", r, c, 0, float(value)))  # NUMBER
    if isinstance(value, str):
        raw = value.encode("utf-16-le")
        return _record(0x0204, struct.pack("<HHHHB", r, c, 0, len(value), 1) + raw)  # LABEL, UTF-16
    raise TypeError(f"make_xls has no record for {type(value).__name__}")


def make_xls(sheets: Sequence[Sheet]) -> bytes:
    """A minimal BIFF8 workbook (.xls) in an OLE2 container: BOF, CODEPAGE, BOUNDSHEET8 and EOF, then per sheet
    BOF, DIMENSIONS, LABEL / NUMBER / BOOLERR cells, MERGECELLS and EOF. Small sheets only (``make_cfb``)."""
    bodies = []
    for sheet in sheets:
        width = max((len(r) for r in sheet.rows), default=0)
        cells = b"".join(
            _xls_cell(r, c, v) for r, row in enumerate(sheet.rows) for c, v in enumerate(row) if v is not None
        )
        body = _bof(0x0010) + _record(0x0200, struct.pack("<IIHHH", 0, len(sheet.rows), 0, width, 0)) + cells
        if sheet.merges:
            refs = b"".join(struct.pack("<HHHH", *m) for m in sheet.merges)
            body += _record(0x00E5, struct.pack("<H", len(sheet.merges)) + refs)
        bodies.append(body + _record(0x000A, b""))

    def boundsheet(position: int, sheet: Sheet) -> bytes:
        name = sheet.name.encode("utf-16-le")
        return _record(
            0x0085, struct.pack("<IBBBB", position, int(sheet.hidden), 0, len(sheet.name), 1) + name
        )

    head = _bof(0x0005) + _record(0x0042, struct.pack("<H", 1200))
    position = len(head) + sum(len(boundsheet(0, s)) for s in sheets) + 4  # + the globals' EOF
    index = b""
    for sheet, body in zip(sheets, bodies, strict=True):
        index += boundsheet(position, sheet)
        position += len(body)
    return make_cfb({"Workbook": head + index + _record(0x000A, b"") + b"".join(bodies)})


_ODS_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
)
ODS_MIME = "application/vnd.oasis.opendocument.spreadsheet"


def _ods_cell(value: Cell) -> str:
    if value is None:
        return "<table:table-cell/>"
    if isinstance(value, bool):
        kind, attrs, shown = "boolean", f'office:boolean-value="{str(value).lower()}"', str(value).upper()
    elif isinstance(value, int | float):
        kind, attrs, shown = "float", f'office:value="{value!r}"', repr(value)
    elif isinstance(value, dt.date):
        kind, attrs, shown = "date", f'office:date-value="{value.isoformat()}"', value.isoformat()
    elif isinstance(value, dt.timedelta):
        seconds = int(value.total_seconds())
        iso = f"PT{seconds // 3600:02d}H{seconds % 3600 // 60:02d}M{seconds % 60:02d}S"
        kind, attrs, shown = "time", f'office:time-value="{iso}"', iso
    elif isinstance(value, str):
        kind, attrs, shown = "string", "", value
    else:
        raise TypeError(f"make_ods has no cell for {type(value).__name__}")
    attrs = f" {attrs}" if attrs else ""
    paragraph = f"<text:p>{xml_escape(shown)}</text:p>"
    return f'<table:table-cell office:value-type="{kind}"{attrs}>{paragraph}</table:table-cell>'


def make_ods(sheets: Sequence[Sheet]) -> bytes:
    """A minimal OpenDocument spreadsheet: ``mimetype`` (stored, first), a manifest and ``content.xml``. Merged and
    hidden sheets need styles this builder does not write: ``merges`` and ``hidden`` are ignored."""
    tables = "".join(
        f'<table:table table:name="{xml_escape(s.name)}">'
        + "".join("<table:table-row>" + "".join(map(_ods_cell, row)) + "</table:table-row>" for row in s.rows)
        + "</table:table>"
        for s in sheets
    )
    content = (
        f'<?xml version="1.0" encoding="UTF-8"?><office:document-content {_ODS_NS} office:version="1.2">'
        f"<office:body><office:spreadsheet>{tables}</office:spreadsheet></office:body></office:document-content>"
    )
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?><manifest:manifest manifest:version="1.2" '
        'xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
        f'<manifest:file-entry manifest:full-path="/" manifest:media-type="{ODS_MIME}"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/></manifest:manifest>'
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), ODS_MIME)
        zf.writestr("META-INF/manifest.xml", manifest, zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content, zipfile.ZIP_DEFLATED)
    return out.getvalue()


_FORMULA = re.compile(r"<f(?:\s[^>]*)?>(.*?)</f>", re.S)


def _rewrite_cells(path: Path, sheet: str, edit: Callable[[str, str, str], str], refs: Iterable[str]) -> None:
    """Rewrite cells ``refs`` of one worksheet of an .xlsx in place: ``edit(ref, attrs, body)`` returns the new
    ``<c>`` element (openpyxl writes formula cells as ``<c r="E6"><f>SUM(B6:D6)</f><v /></c>``)."""
    with zipfile.ZipFile(path) as zf:
        part = ooxml.sheet_parts(zf)[sheet]
        items = [(info, zf.read(info)) for info in zf.infolist()]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for info, data in items:
            if info.filename == part:
                text = data.decode("utf-8")
                for ref in refs:
                    pattern = re.compile(rf'<c r="{ref}"(?P<attrs>[^>]*?)(?:/>|>(?P<body>.*?)</c>)', re.S)
                    found = pattern.search(text)
                    if found is None:
                        raise KeyError(f"{sheet}!{ref} is not in the sheet XML")
                    new = edit(ref, found["attrs"], found["body"] or "")
                    text = text[: found.start()] + new + text[found.end() :]
                data = text.encode("utf-8")
            zf.writestr(info, data)
    path.write_bytes(out.getvalue())


def set_formula_results(path: Path, sheet: str, results: dict[str, str | float]) -> None:
    """Give formula cells the saved result Excel would have written: a number, text, or an error (``#DIV/0!``)."""

    def edit(ref: str, attrs: str, body: str) -> str:
        formula = _FORMULA.search(body)
        if formula is None:
            raise ValueError(f"{sheet}!{ref} holds no formula")
        value = results[ref]
        attrs = re.sub(r'\st="[^"]*"', "", attrs)
        if isinstance(value, str):
            attrs += ' t="e"' if value.startswith("#") else ' t="str"'
        return f'<c r="{ref}"{attrs}>{formula[0]}<v>{xml_escape(str(value))}</v></c>'

    _rewrite_cells(path, sheet, edit, results)


def share_formulas(path: Path, sheet: str, cells: Sequence[str]) -> None:
    """Turn formula cells into one shared formula, as Excel writes a filled-down column: the first cell keeps the
    text (``<f t="shared" ref="E6:E8" si="0">``), the others only point at it (``<f t="shared" si="0"/>``)."""
    first, last = cells[0], cells[-1]

    def edit(ref: str, attrs: str, body: str) -> str:
        formula = _FORMULA.search(body)
        if formula is None:
            raise ValueError(f"{sheet}!{ref} holds no formula")
        if ref == first:
            shared = f'<f t="shared" ref="{first}:{last}" si="0">{formula[1]}</f>'
        else:
            shared = '<f t="shared" si="0"/>'
        return f'<c r="{ref}"{attrs}>{body.replace(formula[0], shared)}</c>'

    _rewrite_cells(path, sheet, edit, cells)


# ------------------------------------------------------------------------------------------------------ clamd
Reply = Callable[[bytes], "str | None"]


def _default_reply(data: bytes) -> str | None:
    return "stream: Eicar-Test-Signature FOUND" if eicar() in data else "stream: OK"


class FakeClamd:
    """clamd on 127.0.0.1:<random port>. ``reply(stream) -> line`` decides the verdict; None hangs up silently.

    ``limit`` mimics StreamMaxLength: past it the server answers ``size limit exceeded`` and closes. ``hang`` makes
    it accept the stream and never answer (for timeouts).
    """

    def __init__(
        self, reply: Reply = _default_reply, *, limit: int | None = None, hang: bool = False
    ) -> None:
        self.reply, self.limit, self.hang = reply, limit, hang
        self.streams: list[bytes] = []
        self.frames: list[int] = []
        self.commands: list[bytes] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> FakeClamd:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server is None:
            return
        self._server.close()
        for task in list(self._handlers):  # wait_closed() waits for open connections, hung ones included
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        try:
            command = await reader.readuntil(b"\0")
            self.commands.append(command)
            if command == b"zVERSION\0":
                writer.write(b"ClamAV 1.5.5/28196/Thu Dec  3 10:00:00 2026\0")
            elif command == b"zPING\0":
                writer.write(b"PONG\0")
            elif command == b"zINSTREAM\0":
                await self._instream(reader, writer)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            if task is not None:
                self._handlers.discard(task)

    async def _instream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        data = bytearray()
        while True:
            (size,) = struct.unpack("!I", await reader.readexactly(4))
            if size == 0:
                break
            self.frames.append(size)
            data += await reader.readexactly(size)
            if self.limit is not None and len(data) > self.limit:
                writer.write(b"INSTREAM size limit exceeded. ERROR\0")
                return
        self.streams.append(bytes(data))
        if self.hang:
            await asyncio.sleep(3600)
        line = self.reply(bytes(data))
        if line is not None:
            writer.write(line.encode() + b"\0")


# --------------------------------------------------------------------------------------------------------- S3
class FakeS3:
    """Enough of boto3's S3 client for the scan step: ``get_object`` with an optional ``Range``."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects
        self.ranges: list[tuple[int, int]] = []

    def get_object(self, *, Bucket: str, Key: str, Range: str | None = None) -> dict[str, Any]:  # noqa: N803
        data = self.objects[Key]
        if Range is not None:
            start, end = (int(x) for x in Range.removeprefix("bytes=").split("-"))
            self.ranges.append((start, end))
            data = data[start : end + 1]
        return {"Body": io.BytesIO(data)}


# ------------------------------------------------------------------------------------------------------ parsers
@dataclass
class TableSpec:
    name: str
    headers: Sequence[str | None]
    rows: list[tuple[list[str | None], str]]
    locator: dict[str, str | int] = field(default_factory=lambda: {"table": 1})
    warnings: list[str] = field(default_factory=list)


@dataclass
class FakeParser:
    """A parser plugin for tests: yields ``tables`` in batches of ``batch_rows``, then raises ``error`` if set."""

    name: str = "fake"
    formats: frozenset[str] = frozenset({"text"})
    score: float = 1.0
    tables: list[TableSpec] = field(default_factory=list)
    error: Exception | None = None
    version: str = "1"
    batch_rows: int = 2
    seen: list[ParseSource] = field(default_factory=list)

    def detect(self, sniff: SniffResult) -> float:
        return self.score

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        self.seen.append(source)
        for spec in self.tables:
            meta = TableMeta.from_headers(spec.name, spec.locator, spec.headers, spec.warnings)
            yield ExtractedTable(meta, record_batches(meta.columns, spec.rows, batch_rows=self.batch_rows))
        if self.error is not None:
            raise self.error


def snapshot(tables: Iterable[ExtractedTable]) -> list[dict[str, Any]]:
    """Every table with its rows; warnings are read after the rows, as the Bronze writer does. Declared column
    types appear only for typed formats (``source_types``), a dataset's name and key where the table brings them."""
    out: list[dict[str, Any]] = []
    for table in tables:
        rows = [row for batch in table.batches for row in batch.to_pylist()]
        meta = table.meta
        entry: dict[str, Any] = {
            "name": meta.name,
            "locator": dict(meta.locator),
            "columns": list(meta.columns),
            "original_columns": list(meta.original_columns),
        }
        if meta.source_types:
            entry["source_types"] = list(meta.source_types)
        if meta.dataset is not None:
            entry["dataset"], entry["key"] = meta.dataset, list(meta.key)
        entry["warnings"] = list(meta.warnings)
        entry["rows"] = rows
        out.append(entry)
    return out


# ------------------------------------------------------------------------------------------- dBase / FoxPro
@dataclass(frozen=True)
class DbfField:
    """A field of :func:`make_dbf`: name, type letter, size, decimals and the Visual FoxPro flags byte."""

    name: str
    type: str
    length: int
    decimals: int = 0
    flags: int = 0


def make_dbf(
    fields: Sequence[DbfField],
    records: Sequence[Sequence[bytes]],
    *,
    version: int = 0x03,
    language_driver: int = 0x03,
    deleted: Iterable[int] = (),
    count: int | None = None,
    end_mark: bool = True,
) -> bytes:
    """A .dbf table. Each record value is the field's raw bytes, padded with blanks to the field size (too long is an
    error); ``deleted`` holds 0-based record positions marked ``*``; ``count`` overrides the header's record count."""
    dead = set(deleted)
    record_len = 1 + sum(f.length for f in fields)
    header_len = 32 + 32 * len(fields) + 1 + (263 if version in (0x30, 0x31, 0x32) else 0)
    out = bytearray(32)
    out[0] = version
    out[1:4] = bytes((124, 12, 5))  # last update 2024-12-05
    out[4:8] = struct.pack("<I", len(records) if count is None else count)
    out[8:10] = struct.pack("<H", header_len)
    out[10:12] = struct.pack("<H", record_len)
    out[29] = language_driver
    offset = 1
    for f in fields:
        d = bytearray(32)
        d[0:11] = f.name.encode("latin-1")[:10].ljust(11, b"\x00")
        d[11] = ord(f.type)
        d[12:16] = struct.pack("<I", offset)
        d[16] = f.length & 0xFF
        d[17] = f.length >> 8 if f.type == "C" else f.decimals
        d[18] = f.flags
        out += d
        offset += f.length
    out += b"\x0d"
    out += bytes(header_len - len(out))
    for n, values in enumerate(records):
        if len(values) != len(fields):
            raise ValueError(f"record {n} has {len(values)} values for {len(fields)} fields")
        out += b"*" if n in dead else b" "
        for f, value in zip(fields, values, strict=True):
            if len(value) > f.length:
                raise ValueError(f"value of {f.name} is longer than {f.length} bytes")
            out += value.ljust(f.length, b" ")
    if end_mark:
        out += b"\x1a"
    return bytes(out)


def make_fpt(memos: Sequence[tuple[int, bytes]], block: int = 64) -> tuple[bytes, list[int]]:
    """A FoxPro memo file: ``(type, data)`` memos (1 text, 0 picture, 2 object) and the block number of each."""
    out = bytearray(512)
    indices: list[int] = []
    for kind, data in memos:
        indices.append(len(out) // block)
        out += struct.pack(">II", kind, len(data)) + data
        out += bytes(-len(out) % block)
    out[0:4] = struct.pack(">I", len(out) // block)
    out[6:8] = struct.pack(">H", block)
    return bytes(out), indices


def make_dbt(memos: Sequence[bytes], *, dbase4: bool = False, block: int = 512) -> tuple[bytes, list[int]]:
    """A dBase memo file: dBase III (text ending at 0x1A 0x1A, 512-byte blocks) or dBase IV (length-prefixed)."""
    size = block if dbase4 else 512
    out = bytearray(size)
    indices: list[int] = []
    for data in memos:
        indices.append(len(out) // size)
        out += DB4_HEAD + struct.pack("<I", len(data) + 8) + data if dbase4 else data + b"\x1a\x1a"
        out += bytes(-len(out) % size)
    out[0:4] = struct.pack("<I", len(out) // size)
    if dbase4:
        out[20:22] = struct.pack("<H", block)
    return bytes(out), indices


DB4_HEAD = b"\xff\xff\x08\x00"
