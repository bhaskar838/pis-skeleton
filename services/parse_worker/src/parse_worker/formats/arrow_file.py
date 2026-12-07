"""The lengths in an Arrow IPC file (``.arrow``, Feather version 2), checked before pyarrow reads it (P1-T14).

pyarrow 26 (Arrow C++ ``ipc/message.cc``, ``ipc/reader.cc``) trusts two lengths until after it has allocated what
they ask for:

* With field projection (``IpcReadOptions.included_fields``, which the columnar parser passes) a message's body is
  allocated at the length the message itself declares, and only then compared with the length the file's footer
  gives for it (a length Arrow has checked against the file's size). The damaged-file fuzzer changed one byte of a
  Feather file and the batch asked for 96 GB.
* A compressed buffer starts with its uncompressed length, allocated as declared before the buffer is decompressed
  and the length compared with what came out. LZ4 cannot produce more than 255 bytes, nor ZSTD more than 32,768
  (a 128 KiB block from a 4-byte RLE block), from each byte it reads; twice that is allowed here.

Both are verdicts Arrow reaches itself; here they come before the allocation: ``CORRUPT_FILE``. The flatbuffers
(``File.fbs``, ``Message.fbs``) are read field by field, the dictionaries first and then the record batches, as
Arrow reads them; where Arrow would stop on its own (no magic, a footer or block it rejects) there is no verdict.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import BinaryIO

MAGIC = b"ARROW1"
CONTINUATION = 0xFFFFFFFF
BLOCK = 24  # struct Block { offset: long; metaDataLength: int; (4 bytes padding) bodyLength: long }
BUFFER = 16  # struct Buffer { offset: long; length: long }
DICTIONARY_BATCH, RECORD_BATCH = 2, 3  # MessageHeader
# CompressionType -> the most bytes a compressed byte may stand for (twice the codec's own limit)
MOST_PER_BYTE = {0: 2 * 255, 1: 2 * 32_768}  # LZ4_FRAME, ZSTD
BODY_LENGTH_DIFFERS = "a message's body length differs from the one in the file's footer"
OVERSTATED = "a compressed buffer declares more bytes than its codec can produce from it"


class _NoVerdictError(Exception):
    """Arrow stops on these bytes with an error of its own."""


def damaged_lengths(path: Path) -> str | None:
    """Why pyarrow would allocate more than this file holds; ``None`` when it would not, or when Arrow rejects the
    file on its own first."""
    try:
        with path.open("rb") as fh:
            return _File(fh).check()
    except _NoVerdictError:
        return None


class _File:
    def __init__(self, fh: BinaryIO) -> None:
        self.fh = fh
        self.size = fh.seek(0, 2)

    def check(self) -> str | None:
        if self.size <= 2 * len(MAGIC) + 4:
            raise _NoVerdictError
        tail = self._read(self.size - len(MAGIC) - 4, len(MAGIC) + 4)
        footer_length = _read(tail, 0, "<i")
        if tail[4:] != MAGIC or not 0 < footer_length <= self.size - 2 * len(MAGIC) - 4:
            raise _NoVerdictError
        footer = _Table.root(self._read(self.size - len(MAGIC) - 4 - footer_length, footer_length))
        for block in [*footer.structs(2, BLOCK), *footer.structs(3, BLOCK)]:  # dictionaries, record batches
            problem = self._message(*struct.unpack("<qi4xq", block))
            if problem is not None:
                return problem
        return None

    def _message(self, offset: int, metadata_length: int, body_length: int) -> str | None:
        """A block's message, as ``FileBlockFromFlatbuffer``, ``CheckAligned`` and ``ReadMessage`` take it."""
        if (
            min(offset, metadata_length, body_length) < 0
            or offset + metadata_length + body_length > self.size
        ):
            raise _NoVerdictError
        if offset % 8 or metadata_length % 8 or body_length % 8:
            raise _NoVerdictError
        prefix = self._read(offset, min(metadata_length, 8))
        start = 8 if _read(prefix, 0, "<I") == CONTINUATION else 4  # legacy files have no continuation marker
        length = _read(prefix, start - 4, "<i")
        if length <= 0 or start + length > metadata_length:
            raise _NoVerdictError
        message = _Table.root(self._read(offset + start, length))
        if message.scalar(3, "<q", 0) != body_length:
            return BODY_LENGTH_DIFFERS
        header = message.table(2)
        kind = message.scalar(1, "<B", 0)
        if header is not None and kind == DICTIONARY_BATCH:
            header = header.table(1)  # the dictionary's record batch
        elif kind != RECORD_BATCH:
            header = None
        if header is None or (compression := header.table(3)) is None:
            return None
        most = MOST_PER_BYTE.get(compression.scalar(0, "<b", 0))
        if most is None or compression.scalar(1, "<b", 0) != 0:  # a codec or method Arrow does not read
            raise _NoVerdictError
        body = offset + metadata_length
        for buffer in header.structs(2, BUFFER):
            at, length = struct.unpack("<qq", buffer)
            if length < 8 or at < 0 or at + length > body_length:
                continue  # empty, or a buffer Arrow rejects when it gets to it
            if _read(self._read(body + at, 8), 0, "<q") > most * (length - 8):
                return OVERSTATED
        return None

    def _read(self, at: int, length: int) -> bytes:
        if at < 0 or length < 0 or at + length > self.size:
            raise _NoVerdictError
        self.fh.seek(at)
        data = self.fh.read(length)
        if len(data) != length:
            raise _NoVerdictError
        return data


class _Table:
    """A flatbuffers table: its fields, by number, through its vtable."""

    def __init__(self, buf: bytes, pos: int) -> None:
        self.buf, self.pos = buf, pos
        self.vtable = pos - _read(buf, pos, "<i")
        self.vtable_size = _read(buf, self.vtable, "<H")

    @classmethod
    def root(cls, buf: bytes) -> _Table:
        return cls(buf, _read(buf, 0, "<I"))

    def scalar(self, field: int, fmt: str, default: int) -> int:
        at = self._slot(field)
        return _read(self.buf, self.pos + at, fmt) if at else default

    def table(self, field: int) -> _Table | None:
        at = self._target(field)
        return None if at is None else _Table(self.buf, at)

    def structs(self, field: int, size: int) -> list[bytes]:
        at = self._target(field)
        if at is None:
            return []
        count = _read(self.buf, at, "<I")
        start = at + 4
        if start + count * size > len(self.buf):
            raise _NoVerdictError
        return [self.buf[start + i * size : start + (i + 1) * size] for i in range(count)]

    def _slot(self, field: int) -> int:
        at = 4 + 2 * field
        return _read(self.buf, self.vtable + at, "<H") if at + 2 <= self.vtable_size else 0

    def _target(self, field: int) -> int | None:
        at = self._slot(field)
        if not at:
            return None
        return self.pos + at + _read(self.buf, self.pos + at, "<I")


def _read(buf: bytes, at: int, fmt: str) -> int:
    if at < 0:  # struct would count from the end
        raise _NoVerdictError
    try:
        return int(struct.unpack_from(fmt, buf, at)[0])
    except struct.error:
        raise _NoVerdictError from None
