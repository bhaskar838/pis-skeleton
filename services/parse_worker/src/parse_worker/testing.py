"""Test helpers for the ingest worker (imported by tests only; nothing here runs in production).

* ``make_cfb``   builds minimal OLE2 (Compound File Binary v3) files: 512-byte sectors, one FAT sector (files stay
  under 64 KiB), the directory as a right-sibling chain under the root, streams below 4096 bytes in the mini stream.
* ``FakeClamd``  an in-process clamd that speaks INSTREAM / VERSION / PING over TCP.
* ``FakeS3``     ``get_object`` with ``Range`` over in-memory objects.
* ``FakeParser`` a format parser plugin that yields the tables it was given (or fails as told).
* ``snapshot``   a parser's output as plain data, for golden files (``tests/corpus/<family>/<file>.json``).
* ``eicar()``    the EICAR anti-virus test string, assembled at run time so no source file contains it (desktop
  scanners would otherwise quarantine this file).
"""

from __future__ import annotations

import asyncio
import io
import struct
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from parse_worker.contracts import SniffResult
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
    names = [*streams, *storages]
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

    entries = [
        _entry("Root Entry", ROOT, child=1 if names else NOSTREAM, start=root_start, size=len(mini_stream))
    ]
    for i, name in enumerate(names, start=1):
        right = i + 1 if i < len(names) else NOSTREAM
        if name in streams:
            start, size = starts[name]
            entries.append(_entry(name, STREAM, right=right, start=start, size=size))
        else:
            entries.append(_entry(name, STORAGE, right=right))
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
    """Every table with its rows; warnings are read after the rows, as the Bronze writer does."""
    out: list[dict[str, Any]] = []
    for table in tables:
        rows = [row for batch in table.batches for row in batch.to_pylist()]
        meta = table.meta
        out.append(
            {
                "name": meta.name,
                "locator": dict(meta.locator),
                "columns": list(meta.columns),
                "original_columns": list(meta.original_columns),
                "warnings": list(meta.warnings),
                "rows": rows,
            }
        )
    return out
